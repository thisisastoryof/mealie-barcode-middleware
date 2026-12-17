import json
import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler

from app.config import settings
from app.database import SessionLocal
from app.events import scan_events
from app.models import BarcodeMapping, Item, Activity, RetryQueue
from app.services.mealie import post_shopping_item, sync_items
from app.utils import utcnow

logger = logging.getLogger(__name__)
scheduler = BackgroundScheduler()


def _run_item_sync():
    """Background job: sync Mealie items."""
    logger.info("Running scheduled item sync")
    db = SessionLocal()
    try:
        sync_items(db)
    except Exception as e:
        logger.error(f"Scheduled item sync failed: {e}")
    finally:
        db.close()


def _process_retry_queue():
    """Background job: retry failed Mealie shopping list additions."""
    from app.pause import is_paused

    db = SessionLocal()
    try:
        if is_paused(db):
            logger.debug("Retry queue skipped — shopping list is paused")
            return

        now = utcnow()
        pending = (
            db.query(RetryQueue)
            .filter(RetryQueue.next_retry_at <= now)
            .order_by(RetryQueue.next_retry_at.asc())
            .all()
        )
        if not pending:
            return

        logger.info(f"Processing {len(pending)} retry queue items")

        for item in pending:
            try:
                payload = json.loads(item.payload)
            except (json.JSONDecodeError, TypeError):
                logger.error(f"Dropping unreadable retry payload for {item.barcode}")
                item.last_error = "Unreadable queued payload"
                _create_retry_failed_activity(item, db)
                db.delete(item)
                continue

            # The shopping list id is frozen into the payload when the scan is
            # queued. Always send to the list configured *now*, so fixing the
            # setting also fixes what is already waiting in the queue.
            if settings.mealie_shopping_list_id:
                payload["shoppingListId"] = settings.mealie_shopping_list_id
                item.payload = json.dumps(payload)

            success, _created_id, error = post_shopping_item(payload)
            if success:
                db.delete(item)
                logger.info(f"Retry success for barcode={item.barcode}")
                continue

            item.attempts += 1
            item.last_error = error
            if item.attempts >= settings.max_retry_attempts:
                _create_retry_failed_activity(item, db)
                db.delete(item)
                logger.warning(
                    f"Retry permanently failed for {item.barcode} after "
                    f"{item.attempts} attempts: {error}"
                )
            else:
                backoff = min(2**item.attempts, 480)
                item.next_retry_at = now + timedelta(minutes=backoff)
                logger.warning(f"Retry failed for {item.barcode}: {error}, next retry in {backoff}m")

        db.commit()
    finally:
        db.close()


def _create_retry_failed_activity(item: RetryQueue, db):
    """Create an activity entry when a retry queue item permanently fails."""
    try:
        payload = json.loads(item.payload)
        item_hint = payload.get("note") or None
        food_id = payload.get("foodId")
        if not item_hint and food_id:
            food = db.get(Item, food_id)
            item_hint = food.name if food else food_id
        item_hint = item_hint or item.barcode
    except (json.JSONDecodeError, TypeError):
        item_hint = item.barcode

    title = "Failed to add to shopping list"
    reason = item.last_error or "Mealie did not accept the item"
    message = f"{item_hint} — gave up after {item.attempts} attempts ({reason})"

    db.add(Activity(
        barcode=item.barcode,
        title=title,
        message=message,
        result="retry_failed",
    ))

    # Emit real-time SSE event so open browsers get a toast + browser notification
    scan_events.publish_threadsafe("scan", {
        "barcode": item.barcode,
        "result": "retry_failed",
        "item": str(item_hint),
    })


def _purge_old_activities():
    """Delete read activity entries older than 7 days."""
    db = SessionLocal()
    try:
        cutoff = utcnow() - timedelta(days=7)
        deleted = (
            db.query(Activity)
            .filter(Activity.is_read == True, Activity.created_at < cutoff)
            .delete()
        )
        db.commit()
        if deleted:
            logger.info(f"Purged {deleted} old read activities")
    except Exception as e:
        logger.error(f"Activity purge failed: {e}")
    finally:
        db.close()


def start_scheduler():
    """Start the APScheduler with item sync and retry queue jobs."""
    # Run initial sync if no items exist yet (first run)
    db = SessionLocal()
    try:
        if db.query(Item).first() is None:
            logger.info("No items found — running initial Mealie sync")
            try:
                sync_items(db)
            except Exception as e:
                logger.warning(f"Initial sync failed (will retry on schedule): {e}")
    finally:
        db.close()

    scheduler.add_job(
        _run_item_sync,
        "interval",
        hours=settings.item_sync_interval_hours,
        id="item_sync",
        replace_existing=True,
    )
    scheduler.add_job(
        _process_retry_queue,
        "interval",
        minutes=2,
        id="retry_queue",
        replace_existing=True,
    )
    scheduler.add_job(
        _purge_old_activities,
        "interval",
        hours=24,
        id="activity_purge",
        replace_existing=True,
    )
    scheduler.start()
    logger.info("Scheduler started (item sync + retry queue + activity purge)")


def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)

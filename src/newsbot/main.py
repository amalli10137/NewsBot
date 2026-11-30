"""Always-on NewsBot async daemon: news collectors, IG DM relay, briefs, and iMessage loop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import signal
from datetime import datetime

from newsbot.collectors import (
    AuthExpiredError,
    BaseCollector,
    HackerNewsCollector,
    InstagramDmCollector,
    RedditCollector,
    RssCollector,
    XPlaywrightCollector,
    YouTubeCollector,
    format_ig_dm_relay,
)
from newsbot.config import NewsBotConfig
from newsbot.db.store import NewsBotStore
from newsbot.imessage import ChatAgent, IMessageReader, IMessageSender
from newsbot.pipeline import (
    AccountDiscoveryEngine,
    BreakingGate,
    BriefSynthesizer,
    GeminiClient,
    TriageEngine,
    is_quiet_hours,
)

logger = logging.getLogger("newsbot.daemon")

IG_INITIALIZED_KV_KEY = "ig_dm_baseline_initialized"


class NewsBotDaemon:
    """Orchestrates continuous polling, IG DM relay, scheduled briefs, and real-time iMessage chat."""

    def __init__(self, cfg: NewsBotConfig) -> None:
        self.cfg = cfg
        self.store = NewsBotStore(cfg.db_path)
        self.llm = GeminiClient(cfg.gemini_api_key or "")
        self.triage = TriageEngine(cfg, self.store, self.llm)
        self.breaking = BreakingGate(cfg, self.store)
        self.synthesizer = BriefSynthesizer(cfg, self.store, self.llm)
        self.account_discovery = AccountDiscoveryEngine(cfg, self.store, self.llm)
        self.sender = IMessageSender(cfg.imessage, cfg.user.imessage_handle, self.store)
        self.reader = IMessageReader(
            cfg.imessage.resolved_chat_db_path,
            cfg.user.imessage_handle,
            self.store,
        )
        self.chat_agent = ChatAgent(
            cfg,
            self.store,
            self.llm,
            self.synthesizer,
            on_collect_now=lambda: self.run_collect_and_triage_once(send_breaking=False),
            on_check_ig_now=self.run_ig_dm_relay_once,
            on_discover_accounts=self.account_discovery.discover_and_prune,
        )
        self.collectors: list[BaseCollector] = self._build_collectors()
        self.ig_collector = InstagramDmCollector(cfg.collectors.instagram_dm, cfg.browser)
        self._stop_event = asyncio.Event()

    def _build_collectors(self) -> list[BaseCollector]:
        cols: list[BaseCollector] = []
        if self.cfg.collectors.rss.enabled:
            cols.append(RssCollector(self.cfg.collectors.rss))
        if self.cfg.collectors.reddit.enabled:
            cols.append(RedditCollector(self.cfg.collectors.reddit))
        if self.cfg.collectors.youtube.enabled:
            cols.append(YouTubeCollector(self.cfg.collectors.youtube))
        if self.cfg.collectors.hackernews.enabled:
            cols.append(HackerNewsCollector(self.cfg.collectors.hackernews))
        if self.cfg.collectors.x.enabled:
            cols.append(
                XPlaywrightCollector(self.cfg.collectors.x, self.cfg.browser, store=self.store)
            )
        return cols

    def close(self) -> None:
        self.store.close()

    async def run_collect_and_triage_once(self, send_breaking: bool = True) -> dict[str, int]:
        """Execute one full collection -> triage -> breaking-news pass."""
        total_inserted = 0

        for collector in self.collectors:
            health = self.store.get_collector_health(collector.name)
            if health and health.status == "auth_expired":
                logger.info(
                    "Skipping collector '%s' while auth_expired (run `newsbot auth %s`)",
                    collector.name,
                    collector.name,
                )
                continue

            try:
                items = await collector.collect()
                inserted = self.store.upsert_raw_items(items)
                total_inserted += inserted
                self.store.record_collector_run(collector.name, status="ok")
                logger.info(
                    "Collector '%s': fetched=%d, new=%d",
                    collector.name,
                    len(items),
                    inserted,
                )
            except AuthExpiredError as exc:
                logger.error("Collector '%s' auth expired: %s", collector.name, exc)
                prev_status = health.status if health else None
                self.store.record_collector_run(
                    collector.name, status="auth_expired", error_msg=str(exc)
                )
                if prev_status != "auth_expired":
                    await self.sender.send(f"⚠️ NewsBot Alert: {exc}")
            except Exception as exc:
                logger.exception("Collector '%s' failed", collector.name)
                updated = self.store.record_collector_run(
                    collector.name, status="error", error_msg=str(exc)
                )
                if updated.consecutive_failures == 3:
                    await self.sender.send(
                        f"⚠️ NewsBot Health: '{collector.name}' collector failed 3 times in a row. "
                        f"Last error: {str(exc)[:220]}"
                    )

        triaged = await self.triage.process_pending()

        alerts_sent = 0
        if send_breaking:
            alerts = self.breaking.evaluate_and_format()
            for cluster_id, alert_text in alerts:
                sent = await self.sender.send(alert_text)
                if sent:
                    self.store.mark_cluster_alerted(cluster_id)
                    alerts_sent += 1

        return {
            "inserted": total_inserted,
            "triaged": triaged,
            "breaking_alerts": alerts_sent,
        }

    async def run_ig_dm_relay_once(self) -> dict[str, int]:
        """Poll Instagram inbox read-only and relay unseen, unmuted DMs to iMessage."""
        if not self.cfg.collectors.instagram_dm.enabled:
            return {"seen": 0, "relayed": 0}

        health = self.store.get_collector_health("instagram_dm")
        if health and health.status == "auth_expired":
            logger.info("Skipping instagram_dm while auth_expired (run `newsbot auth ig`)")
            return {"seen": 0, "relayed": 0}

        try:
            msgs = await self.ig_collector.collect_dms()
            self.store.record_collector_run("instagram_dm", status="ok")
        except AuthExpiredError as exc:
            logger.error("Instagram DM auth expired: %s", exc)
            prev_status = health.status if health else None
            self.store.record_collector_run("instagram_dm", status="auth_expired", error_msg=str(exc))
            if prev_status != "auth_expired":
                await self.sender.send(f"⚠️ NewsBot Alert: {exc}")
            return {"seen": 0, "relayed": 0}
        except Exception as exc:
            logger.exception("Instagram DM collector failed")
            updated = self.store.record_collector_run("instagram_dm", status="error", error_msg=str(exc))
            if updated.consecutive_failures == 3:
                await self.sender.send(
                    f"⚠️ NewsBot Health: Instagram DM relay failed 3 times in a row. Last error: {str(exc)[:200]}"
                )
            return {"seen": 0, "relayed": 0}

        # On first run, baseline existing inbox messages so we don't spam historical DMs
        if self.store.get_kv(IG_INITIALIZED_KV_KEY) != "1":
            self.store.record_ig_messages(msgs, mark_relayed=True)
            self.store.set_kv(IG_INITIALIZED_KV_KEY, "1")
            logger.info("Baselined %d existing Instagram DM(s) without relaying", len(msgs))
            return {"seen": len(msgs), "relayed": 0}

        new_msgs = self.store.record_ig_messages(msgs, mark_relayed=False)
        to_relay = [
            m
            for m in new_msgs
            if not self.store.is_ig_thread_muted(m.thread_id, m.sender_username)
        ]
        if not to_relay:
            return {"seen": len(msgs), "relayed": 0}

        bubbles = format_ig_dm_relay(to_relay)
        all_ok = True
        for bubble in bubbles:
            ok = await self.sender.send(bubble)
            if not ok:
                all_ok = False
        if all_ok:
            self.store.mark_ig_messages_relayed([(m.thread_id, m.item_id) for m in to_relay])

        return {"seen": len(msgs), "relayed": len(to_relay) if all_ok else 0}

    async def send_brief_now(
        self,
        brief_type: str = "on_demand",
        since_hours: int = 16,
        include_already_briefed: bool = False,
    ) -> str | None:
        if brief_type == "discovery":
            res = await self.synthesizer.generate_discovery_brief(
                since_hours=since_hours,
                include_already_briefed=include_already_briefed,
            )
        else:
            res = await self.synthesizer.generate_brief(
                brief_type=brief_type,
                since_hours=since_hours,
                include_already_briefed=include_already_briefed,
            )
        if not res:
            return None
        _, text = res
        await self.sender.send(text)
        return text

    async def run_forever(self) -> None:
        """Start all daemon loops and wait until SIGINT/SIGTERM."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, self._stop_event.set)

        logger.info("NewsBot daemon starting (timezone=%s)", self.cfg.user.timezone)
        tasks = [
            asyncio.create_task(self._poll_collectors_loop(), name="collectors_loop"),
            asyncio.create_task(self._schedule_briefs_loop(), name="briefs_loop"),
        ]

        if self.cfg.collectors.instagram_dm.enabled:
            tasks.append(asyncio.create_task(self._poll_ig_dms_loop(), name="ig_dm_loop"))
            logger.info("Instagram DM read-only relay loop enabled")

        if self.cfg.imessage.enabled and not self.cfg.imessage.dry_run:
            ok, msg = self.reader.check_access()
            if ok:
                self.reader.ensure_checkpoint()
                tasks.append(
                    asyncio.create_task(self._imessage_listener_loop(), name="imessage_loop")
                )
                logger.info("iMessage listener active (%s)", msg)
            else:
                logger.warning("iMessage listener disabled: %s", msg)
        else:
            logger.info(
                "iMessage listener skipped (dry_run=%s, enabled=%s)",
                self.cfg.imessage.dry_run,
                self.cfg.imessage.enabled,
            )

        await self._stop_event.wait()
        logger.info("Shutdown signal received; stopping tasks...")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.close()
        logger.info("NewsBot daemon stopped cleanly.")

    async def _poll_collectors_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                summary = await self.run_collect_and_triage_once(send_breaking=True)
                logger.info("Cycle complete: %s", summary)
            except Exception:
                logger.exception("Unhandled error in collection/triage cycle")

            now = datetime.now(self.cfg.user.tzinfo)
            quiet = is_quiet_hours(
                now,
                self.cfg.schedule.quiet_hours_start,
                self.cfg.schedule.quiet_hours_end,
            )
            base_mins = (
                self.cfg.schedule.overnight_poll_interval_minutes
                if quiet
                else self.cfg.schedule.poll_interval_minutes
            )
            sleep_secs = base_mins * 60 * random.uniform(0.85, 1.15)
            logger.debug("Sleeping %.0fs until next collection cycle (quiet=%s)", sleep_secs, quiet)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_secs)

    async def _poll_ig_dms_loop(self) -> None:
        # Stagger slightly after boot so initial news collection runs first
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop_event.wait(), timeout=45.0)

        while not self._stop_event.is_set():
            now = datetime.now(self.cfg.user.tzinfo)
            quiet = is_quiet_hours(
                now,
                self.cfg.schedule.quiet_hours_start,
                self.cfg.schedule.quiet_hours_end,
            )
            if not quiet or self.cfg.collectors.instagram_dm.relay_during_quiet_hours:
                try:
                    res = await self.run_ig_dm_relay_once()
                    if res["relayed"] > 0:
                        logger.info("Relayed %d Instagram DM(s)", res["relayed"])
                except Exception:
                    logger.exception("Unhandled error in Instagram DM relay loop")

            base_mins = self.cfg.schedule.ig_poll_interval_minutes * (3 if quiet else 1)
            sleep_secs = base_mins * 60 * random.uniform(0.85, 1.2)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_secs)

    async def _schedule_briefs_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                now = datetime.now(self.cfg.user.tzinfo)
                today = now.strftime("%Y-%m-%d")
                hhmm = now.strftime("%H:%M")

                scheduled_slots: list[tuple[str, str, int]] = [
                    ("morning", self.cfg.schedule.morning_brief, 16),
                    ("evening", self.cfg.schedule.evening_brief, 16),
                ]
                if self.cfg.discovery.enabled and self.cfg.schedule.discovery_brief:
                    scheduled_slots.append(("discovery", self.cfg.schedule.discovery_brief, 36))

                for brief_type, target_hhmm, lookback_hours in scheduled_slots:
                    kv_key = f"last_{brief_type}_brief_date"
                    if hhmm >= target_hhmm and self.store.get_kv(kv_key) != today:
                        target_h, target_m = (int(x) for x in target_hhmm.split(":"))
                        diff_mins = (now.hour * 60 + now.minute) - (target_h * 60 + target_m)
                        if 0 <= diff_mins <= 90:
                            logger.info("Triggering scheduled %s brief", brief_type)
                            await self.send_brief_now(
                                brief_type=brief_type, since_hours=lookback_hours
                            )
                            self.store.set_kv(kv_key, today)

                # Run autonomous X account discovery + signal pruning once per day
                if (
                    self.cfg.collectors.x.enabled
                    and self.cfg.collectors.x.auto_discover_accounts
                    and self.store.get_kv("last_account_discovery_date") != today
                ):
                    try:
                        disc_res = await self.account_discovery.discover_and_prune(max_new=3)
                        self.store.set_kv("last_account_discovery_date", today)
                        logger.info("Daily autonomous X account discovery: %s", disc_res)
                    except Exception:
                        logger.exception("Daily autonomous account discovery failed")
            except Exception:
                logger.exception("Error in scheduled briefs loop")

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)

    async def _imessage_listener_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                inbound = await asyncio.to_thread(self.reader.poll_new_messages)
                for msg in inbound:
                    logger.info(
                        "Inbound iMessage (rowid=%d) from %s: %s",
                        msg.rowid,
                        msg.handle,
                        msg.text[:120],
                    )
                    try:
                        reply = await self.chat_agent.reply(msg.text, sender_handle=msg.handle)
                        await self.sender.send(reply, recipient=msg.handle)
                    except Exception:
                        logger.exception("Failed handling inbound message rowid=%d", msg.rowid)
                        await self.sender.send(
                            "Sorry — I hit an error answering that. Check logs/newsbot.log on the Mac mini.",
                            recipient=msg.handle,
                        )
            except Exception:
                logger.exception("Error polling chat.db")

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.cfg.schedule.imessage_poll_seconds,
                )

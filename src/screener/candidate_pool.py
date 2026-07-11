"""候选池管理 — 排名、重校验、观察列表、快照持久化."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from src.screener.filters import ScoredCandidate

LOG = logging.getLogger(__name__)

# 重校验阈值
INTRADAY_GAIN_MAX_PCT = 6.0  # 当日涨幅超过此值 → 移到观察列表
SMA50_BELOW_THRESHOLD = 0.98  # 价格跌破 SMA50 的 98% → 移除


class CandidatePool:
    """排序候选池 + 盘中重校验.

    职责:
    - 维护候选列表（按 composite 排名）
    - 盘中重校验（价格异常、趋势断裂）
    - 观察列表（涨超 6% 防追高）
    - 快照持久化（SQLite → JSON 文件，轻量）
    """

    def __init__(self) -> None:
        # symbol → ScoredCandidate (活跃候选)
        self.candidates: dict[str, ScoredCandidate] = {}
        # symbol → ScoredCandidate (观察列表)
        self.watchlist: dict[str, ScoredCandidate] = {}
        # 扫描时间戳
        self.last_scan_at: str = ""

    # ── 写入 ───────────────────────────────────────────────────────

    def update(self, scanned: list[ScoredCandidate]) -> int:
        """用新的扫描结果更新候选池.

        新结果合并到现有池：
        - 已在池中的 → 更新分数和触发时间
        - 新的 → 加入
        - 不在新结果中的旧候选 → 保留（等待后续重校验移除）

        Returns:
            新增数量
        """
        added = 0
        now = datetime.now(timezone.utc).isoformat()
        self.last_scan_at = now

        for cand in scanned:
            sym = cand.symbol.upper()
            if sym in self.candidates:
                # 更新已有候选
                existing = self.candidates[sym]
                if cand.composite_score > existing.composite_score:
                    self.candidates[sym] = cand
                    LOG.debug("%s: 分数更新 %.1f → %.1f", sym, existing.composite_score, cand.composite_score)
            elif sym not in self.watchlist:
                self.candidates[sym] = cand
                added += 1

        # P2-3: 移除不再出现在扫描结果中的旧候选（防止池子膨胀到全 S&P 500）
        scanned_symbols = {c.symbol.upper() for c in scanned}
        expired = [sym for sym in list(self.candidates) if sym not in scanned_symbols]
        for sym in expired:
            self.candidates.pop(sym)
        if expired:
            LOG.info("候选池清理: 移除 %d 个过期候选 (剩余 %d)", len(expired), len(self.candidates))

        LOG.info(
            "候选池更新: total=%d added=%d watchlist=%d",
            len(self.candidates),
            added,
            len(self.watchlist),
        )
        return added

    # ── 读取 ───────────────────────────────────────────────────────

    def ranked(self, limit: int | None = None) -> list[ScoredCandidate]:
        """返回按 composite 降序排列的候选列表."""
        sorted_candidates = sorted(
            self.candidates.values(),
            key=lambda c: c.composite_score,
            reverse=True,
        )
        if limit:
            return sorted_candidates[:limit]
        return sorted_candidates

    def get(self, symbol: str) -> ScoredCandidate | None:
        """获取某标的的候选信息."""
        sym = symbol.upper()
        return self.candidates.get(sym) or self.watchlist.get(sym)

    def top(self, n: int = 10) -> list[ScoredCandidate]:
        """返回 Top N 候选."""
        return self.ranked(limit=n)

    # ── 重校验 ─────────────────────────────────────────────────────

    def revalidate(
        self,
        live_prices: dict[str, float],
        sma50_values: dict[str, float] | None = None,
        previous_close: dict[str, float] | None = None,
    ) -> dict[str, list[str]]:
        """盘中重校验.

        检查规则：
        1. 价格跌破 SMA50 → 从候选池移除
        2. 当日涨幅 > 6% 且不是突破首日 → 移到观察列表（防追高）

        Args:
            live_prices: {symbol: current_price}
            sma50_values: {symbol: sma50_value}，可选
            previous_close: {symbol: prev_close}，用于计算涨幅

        Returns:
            {"removed": [symbols], "moved_to_watchlist": [symbols]}
        """
        removed: list[str] = []
        watchlisted: list[str] = []

        for sym, cand in list(self.candidates.items()):
            price = live_prices.get(sym)
            if price is None:
                continue

            # 检查 1: 价格跌破 SMA50
            if sma50_values:
                sma50 = sma50_values.get(sym)
                if sma50 and price < sma50 * SMA50_BELOW_THRESHOLD:
                    removed.append(sym)
                    self.candidates.pop(sym, None)
                    LOG.info("重校验: %s 跌破 SMA50 (price=%.2f sma50=%.2f)", sym, price, sma50)
                    continue

            # 检查 2: 当日涨幅 > 6%（突破首日=条件A 例外，不防追高，R2-P2-11）
            if previous_close and cand.condition != "A":
                prev_close = previous_close.get(sym)
                if prev_close and prev_close > 0:
                    gain_pct = (price / prev_close - 1) * 100
                    if gain_pct > INTRADAY_GAIN_MAX_PCT:
                        # 移入观察列表
                        self.watchlist[sym] = cand
                        self.candidates.pop(sym, None)
                        watchlisted.append(sym)
                        LOG.info("重校验: %s 涨幅 %.1f%% > %.0f%%，移入观察列表", sym, gain_pct, INTRADAY_GAIN_MAX_PCT)

        # watchlist 回迁（R2-P2-12）：涨幅回落到阈值内且未跌破 SMA50 → 放回候选
        restored: list[str] = []
        for sym, cand in list(self.watchlist.items()):
            price = live_prices.get(sym)
            if price is None:
                continue
            prev_close = (previous_close or {}).get(sym)
            sma50 = (sma50_values or {}).get(sym)
            gain_ok = True
            if prev_close and prev_close > 0:
                gain_ok = (price / prev_close - 1) * 100 <= INTRADAY_GAIN_MAX_PCT
            sma_ok = not (sma50 and price < sma50 * SMA50_BELOW_THRESHOLD)
            if gain_ok and sma_ok:
                self.candidates[sym] = cand
                self.watchlist.pop(sym, None)
                restored.append(sym)
                LOG.info("重校验: %s 涨幅回落，从观察列表回迁候选池", sym)

        if removed or watchlisted or restored:
            LOG.info(
                "重校验完成: removed=%d watchlisted=%d restored=%d candidates=%d",
                len(removed),
                len(watchlisted),
                len(restored),
                len(self.candidates),
            )

        return {"removed": removed, "moved_to_watchlist": watchlisted, "restored": restored}

    # ── 快照持久化 ─────────────────────────────────────────────────

    def to_dict(self) -> dict:
        """序列化为字典."""
        return {
            "last_scan_at": self.last_scan_at,
            "candidates": {sym: c.to_dict() for sym, c in self.candidates.items()},
            "watchlist": {sym: c.to_dict() for sym, c in self.watchlist.items()},
        }

    @classmethod
    def from_dict(cls, d: dict) -> "CandidatePool":
        """从字典反序列化."""
        pool = cls()
        pool.last_scan_at = d.get("last_scan_at", "")
        pool.candidates = {
            sym: ScoredCandidate.from_dict(cd)
            for sym, cd in d.get("candidates", {}).items()
        }
        pool.watchlist = {
            sym: ScoredCandidate.from_dict(cd)
            for sym, cd in d.get("watchlist", {}).items()
        }
        return pool

    def save(self, path: Path) -> None:
        """保存快照到 JSON 文件."""
        path.parent.mkdir(parents=True, exist_ok=True)
        data = self.to_dict()
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        LOG.info("候选池快照已保存: %s (%d candidates)", path, len(self.candidates))

    @classmethod
    def load(cls, path: Path) -> "CandidatePool" | None:
        """从 JSON 文件加载快照."""
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            pool = cls.from_dict(data)
            LOG.info("候选池快照已加载: %s (%d candidates)", path, len(pool.candidates))
            return pool
        except Exception as e:
            LOG.warning("候选池快照加载失败: %s: %s", path, e)
            return None

    # ── 统计 ───────────────────────────────────────────────────────

    def stats(self) -> dict:
        """返回候选池统计摘要."""
        if not self.candidates:
            return {"total": 0, "watchlist": len(self.watchlist)}

        scores = [c.composite_score for c in self.candidates.values()]
        conditions = {}
        for c in self.candidates.values():
            conditions[c.condition] = conditions.get(c.condition, 0) + 1

        return {
            "total": len(self.candidates),
            "watchlist": len(self.watchlist),
            "score_max": max(scores),
            "score_min": min(scores),
            "score_avg": round(sum(scores) / len(scores), 1),
            "by_condition": conditions,
            "last_scan_at": self.last_scan_at,
        }

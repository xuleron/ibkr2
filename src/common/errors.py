"""自定义异常类型."""


class IBKR2Error(Exception):
    """ibkr2 基础异常."""


class ConfigError(IBKR2Error):
    """配置错误."""


class IBKRConnectionError(IBKR2Error):
    """IBKR 连接失败."""


class DataFetchError(IBKR2Error):
    """数据拉取失败."""


class CacheError(IBKR2Error):
    """缓存操作失败."""


class UniverseError(IBKR2Error):
    """股票宇宙获取失败."""


class RiskGateError(IBKR2Error):
    """风控拦截."""


class OrderError(IBKR2Error):
    """订单执行错误."""

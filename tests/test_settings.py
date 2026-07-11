def test_risk_config_rejects_vix_reject_gt_halve():
    from src.config.settings import RiskConfig
    try:
        RiskConfig(vix_reject=35, vix_halve=30)
        assert False, "应抛出 ValueError"
    except ValueError as e:
        assert "vix_reject" in str(e)


def test_risk_config_rejects_same_day_exit_gt_max_daily():
    from src.config.settings import RiskConfig
    try:
        RiskConfig(same_day_exit_loss_pct=0.05, max_daily_loss_pct=0.04)
        assert False, "应抛出 ValueError"
    except ValueError as e:
        assert "same_day_exit_loss_pct" in str(e)

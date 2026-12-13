"""The test harness runs Alembic's fileConfig, which must not silence the app's loggers."""
import logging

LOGGER_NAME = "app.services.rule_service"


def test_app_logger_is_not_disabled_by_the_harness():
    assert logging.getLogger(LOGGER_NAME).disabled is False


def test_app_log_record_reaches_caplog_without_re_enabling(caplog):
    logger = logging.getLogger(LOGGER_NAME)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        logger.warning("engine says hello")

    assert [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME] == ["engine says hello"]

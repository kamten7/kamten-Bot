"""验证日志配置、文件输出和请求/轮次上下文。"""

import logging
import os
import tempfile
import unittest
from unittest.mock import patch

from kamten.observability.logging import (
    bind_request_id,
    bind_turn,
    log_file,
    reset_logging,
    reset_request_id,
    reset_turn,
    setup_logging,
)


class LoggingTests(unittest.TestCase):
    """覆盖文件日志、级别回退和关闭开关。"""

    def tearDown(self) -> None:
        """移除本测试安装的处理器，避免影响其他用例。"""
        reset_logging()

    def test_file_log_contains_context_and_requested_level(self):
        """验证文件日志写入级别、请求编号和轮次编号。"""
        with tempfile.TemporaryDirectory() as directory:
            path = setup_logging("DEBUG", role="test", directory=directory)
            try:
                self.assertIsNotNone(path)
                self.assertEqual(log_file(), path)
                logger = logging.getLogger("kamten.test.log")
                request = bind_request_id("abcd1234")
                turn = bind_turn("f" * 32)
                try:
                    logger.debug("调试信息可见")
                    logger.info("请求处理完成")
                finally:
                    reset_turn(turn)
                    reset_request_id(request)
                for handler in logging.getLogger().handlers:
                    handler.flush()
                text = path.read_text(encoding="utf-8")
            finally:
                # Windows 上必须先关闭文件句柄，临时目录才能完整删除。
                reset_logging()
        self.assertIn("DEBUG", text)
        self.assertIn("请求处理完成", text)
        self.assertIn("req=abcd1234", text)
        self.assertIn("turn=" + "f" * 32, text)
        self.assertIn("[test:", text)

    def test_file_log_can_be_disabled(self):
        """验证关闭开关不创建文件，只保留终端输出。"""
        with patch.dict(os.environ, {"KAMTEN_LOG_FILE": "off"}):
            path = setup_logging("INFO", role="test", directory="ignored")
        self.assertIsNone(path)
        self.assertIsNone(log_file())

    def test_invalid_level_falls_back_to_info(self):
        """验证未知级别名称不会阻止启动，INFO 仍然写入文件。"""
        with tempfile.TemporaryDirectory() as directory:
            path = setup_logging("verbose", role="test", directory=directory)
            try:
                logging.getLogger("kamten.test.log").info("回退后仍记录")
                for handler in logging.getLogger().handlers:
                    handler.flush()
                text = path.read_text(encoding="utf-8")
            finally:
                reset_logging()
        self.assertIn("INFO", text)
        self.assertIn("回退后仍记录", text)

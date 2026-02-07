"""
Connection Manager - 连接状态管理与熔断器

Features:
- 启动时非阻塞连接测试（最多10秒）
- 基于状态机的连接管理（UNKNOWN/HEALTHY/UNHEALTHY/PROBING）
- 防止惊群探测（PROBING 状态只允许一个请求尝试）
- 每个数据源独立管理，互不影响
- 线程安全

Author: Jimi
"""

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from enum import Enum
from threading import Lock
from typing import Callable, Dict, Optional, Tuple

logger = logging.getLogger("mysql_mcp_server")


class ConnectionState(Enum):
    """连接状态枚举"""

    UNKNOWN = "unknown"  # 初始/未知状态
    HEALTHY = "healthy"  # 连接正常
    UNHEALTHY = "unhealthy"  # 连接不可用
    PROBING = "probing"  # 探测中（防止惊群）


@dataclass
class ConnectionManager:
    """
    连接状态管理器

    实现简化的熔断器模式：
    - UNKNOWN: 初始状态，允许尝试连接
    - HEALTHY: 连接正常，允许所有请求
    - UNHEALTHY: 连接失败，拒绝请求直到探测时间
    - PROBING: 探测中，只允许一个请求尝试，其他请求快速失败

    状态转换:
        UNKNOWN --成功--> HEALTHY
        UNKNOWN --失败--> UNHEALTHY
        HEALTHY --网络错误--> UNHEALTHY
        UNHEALTHY --探测时间到--> PROBING (仅一个请求)
        PROBING --成功--> HEALTHY
        PROBING --失败--> UNHEALTHY
    """

    # 数据源名称
    name: str = "default"

    # 配置参数
    startup_timeout: float = field(
        default_factory=lambda: float(os.getenv("MCP_STARTUP_TIMEOUT", "10"))
    )
    probe_interval: float = field(
        default_factory=lambda: float(os.getenv("MCP_PROBE_INTERVAL", "30"))
    )

    # 内部状态（使用下划线前缀表示私有）
    _state: ConnectionState = field(default=ConnectionState.UNKNOWN, init=False)
    _last_failure_time: float = field(default=0, init=False)
    _last_error: Optional[str] = field(default=None, init=False)
    _lock: Lock = field(default_factory=Lock, init=False)

    @property
    def state(self) -> ConnectionState:
        """获取当前状态（线程安全）"""
        with self._lock:
            return self._state

    @property
    def last_error(self) -> Optional[str]:
        """获取最后的错误信息"""
        with self._lock:
            return self._last_error

    def should_allow_connection(self) -> Tuple[bool, str]:
        """
        判断是否允许尝试连接

        Returns:
            Tuple[bool, str]: (是否允许, 原因/错误信息)
            - (True, "") - 允许连接
            - (True, "probe") - 允许探测连接
            - (False, "错误信息") - 拒绝连接
        """
        with self._lock:
            # 健康或未知状态：允许连接
            if self._state in (ConnectionState.HEALTHY, ConnectionState.UNKNOWN):
                return True, ""

            # 探测中：拒绝其他请求，防止惊群
            if self._state == ConnectionState.PROBING:
                return (
                    False,
                    f"[{self.name}] Connection check in progress, please wait...",
                )

            # UNHEALTHY 状态：检查是否到了探测时间
            elapsed = time.time() - self._last_failure_time
            if elapsed >= self.probe_interval:
                # 立即切换到 PROBING 状态，防止其他请求同时探测
                self._state = ConnectionState.PROBING
                logger.info(
                    f"[CONN-MGR:{self.name}] State: UNHEALTHY -> PROBING (after {elapsed:.1f}s)"
                )
                return True, "probe"

            # 未到探测时间：快速失败
            wait_time = int(self.probe_interval - elapsed)
            return (
                False,
                f"[{self.name}] Database unavailable. Retry in {wait_time}s. Last error: {self._last_error}",
            )

    def mark_success(self) -> None:
        """标记连接成功"""
        with self._lock:
            if self._state != ConnectionState.HEALTHY:
                logger.info(
                    f"[CONN-MGR:{self.name}] State: {self._state.value} -> HEALTHY (recovered)"
                )
            self._state = ConnectionState.HEALTHY
            self._last_error = None

    def mark_failure(self, error: str) -> None:
        """标记连接失败（仅用于网络/连接错误）"""
        with self._lock:
            prev_state = self._state
            self._state = ConnectionState.UNHEALTHY
            self._last_failure_time = time.time()
            self._last_error = str(error)[:200]  # 限制错误信息长度

            if prev_state != ConnectionState.UNHEALTHY:
                logger.warning(
                    f"[CONN-MGR:{self.name}] State: {prev_state.value} -> UNHEALTHY: {error}"
                )

    def reset_probe(self) -> None:
        """
        重置探测状态

        当 PROBING 状态下连接失败时调用，
        将状态重置为 UNHEALTHY 但不更新失败时间（保持原有的探测计时）
        """
        with self._lock:
            if self._state == ConnectionState.PROBING:
                self._state = ConnectionState.UNHEALTHY
                logger.info(
                    f"[CONN-MGR:{self.name}] Probe failed, state: PROBING -> UNHEALTHY"
                )

    async def startup_test(self, connect_func: Callable) -> bool:
        """
        启动时异步测试连接（非阻塞）

        Args:
            connect_func: 同步连接函数，返回连接对象

        Returns:
            bool: 连接是否成功
        """
        logger.info(
            f"[CONN-MGR:{self.name}] Starting connection test (timeout={self.startup_timeout}s)..."
        )

        try:
            # 在线程池中执行同步连接，并设置超时
            conn = await asyncio.wait_for(
                asyncio.to_thread(connect_func), timeout=self.startup_timeout
            )
            # 连接成功后关闭
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

            self.mark_success()
            logger.info(f"[CONN-MGR:{self.name}] Connection test successful")
            return True

        except asyncio.TimeoutError:
            with self._lock:
                self._state = ConnectionState.UNKNOWN
                self._last_error = f"Startup timeout ({self.startup_timeout}s)"
            logger.warning(
                f"[CONN-MGR:{self.name}] Connection test timeout, continuing in UNKNOWN state"
            )
            return False

        except Exception as e:
            self.mark_failure(str(e))
            logger.warning(
                f"[CONN-MGR:{self.name}] Connection test failed: {e}, continuing anyway"
            )
            return False

    def get_status(self) -> dict:
        """获取当前状态信息（用于诊断）"""
        with self._lock:
            result = {
                "name": self.name,
                "state": self._state.value,
                "last_error": self._last_error,
            }
            if self._state == ConnectionState.UNHEALTHY:
                elapsed = time.time() - self._last_failure_time
                result["seconds_until_probe"] = max(
                    0, int(self.probe_interval - elapsed)
                )
            return result


# ============================================================================
# 全局管理器注册表（每个数据源独立管理）
# ============================================================================

_managers: Dict[str, ConnectionManager] = {}
_managers_lock = Lock()


def get_manager(datasource: str = "default") -> ConnectionManager:
    """
    获取指定数据源的连接管理器（线程安全）

    Args:
        datasource: 数据源名称

    Returns:
        ConnectionManager: 对应的管理器实例
    """
    with _managers_lock:
        if datasource not in _managers:
            _managers[datasource] = ConnectionManager(name=datasource)
            logger.debug(f"[CONN-MGR] Created manager for datasource: {datasource}")
        return _managers[datasource]


def get_all_managers() -> Dict[str, ConnectionManager]:
    """获取所有管理器（用于诊断）"""
    with _managers_lock:
        return _managers.copy()


def reset_all_managers() -> None:
    """重置所有管理器（用于测试）"""
    global _managers
    with _managers_lock:
        _managers = {}
        logger.info("[CONN-MGR] All managers reset")

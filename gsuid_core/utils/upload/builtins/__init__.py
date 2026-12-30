"""内置标准图床 / 媒体托管驱动集合：GsCore/s3（R2/COS/OSS/MinIO/S3）、GsCore/smms、GsCore/local。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..registry import MediaHostRegistry


def register_builtin_drivers(registry: MediaHostRegistry) -> None:
    """幂等注册框架内置的 3 个标准媒体托管源。"""
    from .s3 import register_builtin_s3
    from .smms import register_builtin_smms
    from .local import register_builtin_local

    register_builtin_s3(registry)
    register_builtin_smms(registry)
    register_builtin_local(registry)

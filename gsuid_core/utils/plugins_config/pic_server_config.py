from typing import Dict

from .models import GSC, GsStrConfig, GsBoolConfig

PIC_UPLOAD_CONIFG: Dict[str, GSC] = {
    "EnablePicSrv": GsBoolConfig(
        "启用将图片转链接发送",
        "发送图片转链接, 适用于某些无法发送本地base64图片的协议端",
        False,
    ),
    "PicUploader": GsStrConfig(
        "默认图床源(兼容旧配置)",
        "旧版单源选项；多源编排与多账户请在控制台「框架配置 → 媒体与图床」管理",
        "local",
        ["smms", "s3", "local"],
    ),
    "AutoDelete": GsBoolConfig(
        "上传完后自动删除(兼容旧配置)",
        "旧版全局开关（仅首次迁移与兼容旧插件使用）；现请在控制台「媒体托管」及各账号策略中设置自动清理",
        True,
    ),
    "smms_token": GsStrConfig("SM.MS API Token", "SM.MS 图床密钥", "", secret=True),
    "s3_provider": GsStrConfig(
        "S3 兼容存储厂商",
        "auto 按 Endpoint 自动推断（兼容旧配置）；也可显式指定 r2 / cos / oss / minio / s3",
        "auto",
        ["auto", "r2", "cos", "oss", "minio", "s3"],
    ),
    "s3_endpoint": GsStrConfig("S3 Endpoint", "S3 兼容 API 终结点 URL（不含桶名）", ""),
    "s3_access_key": GsStrConfig("Access Key", "S3 Access Key ID", "", secret=True),
    "s3_secret_key": GsStrConfig("Secret Key", "S3 Secret Access Key", "", secret=True),
    "s3_bucket": GsStrConfig("Bucket", "存储桶名称", ""),
    "s3_region": GsStrConfig("Region", "区域（留空时 R2 自动用 auto，老配置原值优先保留）", ""),
    "s3_prefix": GsStrConfig("对象前缀", "临时对象目录前缀，例如 gscore-temp/", "gscore-temp/"),
    "s3_public_base": GsStrConfig(
        "公开访问域名（可选）",
        "自定义 CDN / r2.dev 域名；留空时自动生成预签名下载链接",
        "",
    ),
    "PicSrv": GsStrConfig(
        "本地媒体服务外部地址(需公网)",
        "例如 https://img.example.com 或 http://127.0.0.1:8765",
        "",
    ),
    "EnableCleanPicSrv": GsBoolConfig(
        "是否定期清理本地图床",
        "本地图片/媒体文件阅后即焚开关",
        True,
    ),
    "ScheduledCleanPicSrv": GsStrConfig(
        "本地图床定期清理(秒)",
        "本地临时文件保留秒数",
        "180",
    ),
}

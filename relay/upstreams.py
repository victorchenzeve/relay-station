"""上游基础信息。"""
import os

DEFAULT_BASES = {
    "ark": "https://ark.cn-beijing.volces.com/api/v3",
    "dashscope": "https://dashscope.aliyuncs.com/api/v1",
}
UPSTREAM_NAMES = {"ark": "火山方舟", "dashscope": "阿里百炼"}
# 上游是国内服务，默认直连不走系统代理；部署环境需要代理出网时设 RELAY_USE_PROXY=1
USE_PROXY = os.environ.get("RELAY_USE_PROXY") == "1"

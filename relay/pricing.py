"""计价：图片按张 × 分辨率档位系数，视频按秒 × 分辨率单价。单位：分。

models 表 pricing 字段示例：
  图片 {"per": "image", "base": 15, "default_tier": "2K", "tiers": {"1K": 1, "2K": 1, "4K": 2}}
  视频 {"per": "second", "rates": {"480p": 20, "720p": 40, "1080p": 80},
        "default_resolution": "720p", "default_seconds": 5, "max_seconds": 30}
"""
import re

from fastapi import HTTPException


def size_tier(size: str | None, default: str) -> str:
    """把 "2K" / "2048x2048" / "1328*1328" 归到 1K/2K/4K 档。"""
    if not size:
        return default
    s = size.strip().upper()
    if s in ("1K", "2K", "4K"):
        return s
    m = re.fullmatch(r"(\d+)\s*[X*]\s*(\d+)", s)
    if not m:
        raise HTTPException(400, f"无法识别的尺寸：{size}")
    px = int(m.group(1)) * int(m.group(2))
    return "1K" if px <= 1_600_000 else "2K" if px <= 5_000_000 else "4K"


def image_cost(pricing: dict, size: str | None, n: int) -> int:
    tier = size_tier(size, pricing.get("default_tier", "2K"))
    mult = pricing.get("tiers", {}).get(tier, 1)
    return round(pricing["base"] * mult) * n


def video_params(pricing: dict, seconds, resolution: str | None) -> tuple[int, str]:
    sec = int(seconds or pricing.get("default_seconds", 5))
    if not 1 <= sec <= pricing.get("max_seconds", 30):
        raise HTTPException(400, f"视频时长需在 1–{pricing.get('max_seconds', 30)} 秒之间")
    res = (resolution or pricing.get("default_resolution", "720p")).lower()
    if res not in pricing["rates"]:
        raise HTTPException(400, f"不支持的分辨率 {res}，可选：{', '.join(pricing['rates'])}")
    return sec, res


def video_cost(pricing: dict, seconds: int, resolution: str) -> int:
    return pricing["rates"][resolution] * seconds


def describe(kind: str, pricing: dict) -> str:
    if kind == "image":
        tiers = pricing.get("tiers", {})
        extra = "，".join(f"{k}×{v}" for k, v in tiers.items() if v != 1)
        return f"{pricing['base'] / 100:.2f} 元/张" + (f"（{extra}）" if extra else "")
    return "，".join(f"{r} {p / 100:.2f} 元/秒" for r, p in pricing["rates"].items())

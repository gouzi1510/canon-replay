"""天气查询工具（Open-Meteo 公共 API，无需密钥）。

智能体工具表的一部分：轻量、无外部依赖、秒回。
"""

import requests
from langchain_core.tools import tool


@tool
def tianqi(lat: float, lon: float) -> str:
    """查询地区天气。lat 为纬度（北纬为正，如北京 39.9），lon 为经度（东经为正，如北京 116.4）
    返回当前温度、体感温度、天气状况描述。
    """
    try:
        params = {
            "latitude": float(lat),
            "longitude": float(lon),
            "current_weather": "true",
            "timezone": "Asia/Shanghai",
        }

        resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params=params,
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        current = data["current_weather"]

        temp = current.get("temperature")
        wind = current.get("windspeed", 0)
        code = current.get("weathercode", 0)

        # weathercode -> 天气描述
        if code == 0:
            desc = "晴空万里"
        elif code in (1, 2):
            desc = "多云"
        elif code == 3:
            desc = "阴天"
        elif code in (45, 48):
            desc = "有雾"
        elif code in (51, 53, 55, 56, 57):
            desc = "有毛毛雨"
        elif code in (61, 63, 65, 66, 67):
            desc = "有雨"
        elif code in (71, 73, 75, 77):
            desc = "有雪"
        elif code in (80, 81, 82):
            desc = "有阵雨"
        elif code in (85, 86):
            desc = "有阵雪"
        elif code in (95, 96, 99):
            desc = "有雷暴"
        else:
            desc = "天气状况未知"

        return (
            f"天气播报来啦！\n"
            f"当前温度：{temp}℃\n体感天气：{desc}\n风力：{wind}km/h\n"
            f"（坐标 {lat},{lon}，数据来源 Open-Meteo）"
        )
    except (requests.RequestException, ValueError, KeyError) as e:
        return f"天气查询失败（网络或数据异常）：{e}"

"""天气查询工具 - 通过 wttr.in 获取实时天气"""

import json
from typing import Any

import httpx

from tool_registry import tool_registry, ChatToolDefinition


async def execute(args: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    city = args.get("city", "")

    # 通过 wttr.in 获取天气
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"https://wttr.in/{city}?format=j1",
                headers={"Accept-Language": "zh-CN"},
            )
            if resp.status_code != 200:
                return {"city": city, "error": f"HTTP {resp.status_code}"}

            data = resp.json()
            current = data.get("current_condition", [{}])[0]
            forecast = data.get("weather", [{}])
            if not current:
                return {"city": city, "error": f"无法获取 {city} 的天气信息"}

            weather_desc = ""
            desc_list = current.get("weatherDesc", [])
            if desc_list:
                weather_desc = desc_list[0].get("value", "未知")

            # wttr.in 自带 3 天预报：weather[1] 就是明天，含逐小时降水概率。
            # 之前只提取了今天的温度，问「明天会不会下雨」时答不上来。
            tomorrow = forecast[1] if len(forecast) > 1 else {}
            tomorrow_hourly = tomorrow.get("hourly", []) if tomorrow else []
            tomorrow_desc = ""
            tomorrow_rain = ""
            tomorrow_precip = ""
            if tomorrow_hourly:
                noon = tomorrow_hourly[4] if len(tomorrow_hourly) > 4 else tomorrow_hourly[0]
                t_desc_list = noon.get("weatherDesc", [])
                if t_desc_list:
                    tomorrow_desc = t_desc_list[0].get("value", "未知")
                tomorrow_rain = max(
                    (int(h.get("chanceofrain", 0) or 0) for h in tomorrow_hourly if h.get("chanceofrain")),
                    default=0,
                )
                tomorrow_precip = sum(
                    float(h.get("precipMM", 0) or 0) for h in tomorrow_hourly
                )

            return {
                "city": city,
                "weather": weather_desc,
                "temperature": current.get("temp_C", "未知"),
                "feelsLike": current.get("FeelsLikeC", "未知"),
                "temperatureMax": forecast[0].get("maxtempC", "未知") if forecast else "未知",
                "temperatureMin": forecast[0].get("mintempC", "未知") if forecast else "未知",
                "tomorrow_weather": tomorrow_desc or "未知",
                "tomorrow_rain_chance": tomorrow_rain,
                "tomorrow_precip_mm": round(tomorrow_precip, 1) if tomorrow_hourly else "未知",
                "humidity": current.get("humidity", "未知"),
                "windSpeed": current.get("windspeedKmph", "未知"),
                "visibility": current.get("visibility", "未知"),
                "source": "wttr.in",
            }
    except Exception as e:
        return {"city": city, "error": f"天气查询失败: {e}"}


def register():
    tool_registry.register(ChatToolDefinition(
        name="get_weather",
        description="获取指定城市的天气信息，包含当前实时天气和明天的天气预报（含明天降水概率 tomorrow_rain_chance）；用户问明天或未来的天气时以此工具为准",
        parameters={
            "type": "object",
            "properties": {
                "city": {
                    "type": "string",
                    "description": "城市名称，如: 北京",
                }
            },
            "required": ["city"],
        },
        execute=execute,
        format_input=lambda args: f"查询天气: {args.get('city', '')}",
        format_output=lambda r: json.dumps(r, ensure_ascii=False, default=str),
        result_is_authoritative=True,
        planning_category="information",
        decision_weight=0.8,
        keywords=["天气", "温度", "预报", "城市"],
    ))

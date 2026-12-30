from __future__ import annotations

_DISTRICTS = {
    "深圳市": "南山区 福田区 罗湖区 宝安区 龙华区 龙岗区 光明区 坪山区 盐田区 大鹏新区",
    "上海市": "浦东新区 徐汇区 静安区 黄浦区 长宁区 普陀区 虹口区 杨浦区 闵行区 宝山区 嘉定区 松江区 青浦区 奉贤区 金山区 崇明区",
    "北京市": "朝阳区 海淀区 东城区 西城区 丰台区 石景山区 通州区 顺义区 昌平区 大兴区 房山区 亦庄",
    "广州市": "天河区 越秀区 海珠区 白云区 番禺区 黄埔区 荔湾区 南沙区 花都区 增城区 从化区",
    "佛山市": "三水区 南海区 顺德区 禅城区",
    "杭州市": "西湖区 余杭区 滨江区 拱墅区 上城区 萧山区 钱塘区",
    "武汉市": "武昌区 洪山区 江汉区 江岸区 汉阳区 东湖新技术开发区 光谷",
    "珠海市": "香洲区 横琴 金湾区 斗门区",
    "厦门市": "思明区 湖里区 集美区",
    "南京市": "鼓楼区 玄武区 建邺区 江宁区 雨花台区",
    "成都市": "高新区 武侯区 锦江区",
    "苏州市": "工业园区 姑苏区 吴中区",
    "西安市": "雁塔区 长安区",
}
DISTRICT_TO_CITY = {d: city for city, names in _DISTRICTS.items() for d in names.split()}
CN_CITY_SHORT_NAMES = {
    "北京", "上海", "天津", "重庆", "深圳", "广州", "珠海", "东莞", "佛山", "惠州", "中山",
    "杭州", "宁波", "温州", "嘉兴", "绍兴", "南京", "苏州", "无锡", "常州", "南通",
    "武汉", "成都", "西安", "厦门", "福州", "长沙", "合肥", "郑州", "青岛", "济南",
    "大连", "沈阳", "长春", "哈尔滨", "石家庄", "昆明", "贵阳", "南宁", "海口", "三亚", "南昌", "太原", "兰州",
}


def normalize_city(raw_city: str) -> str:
    if not raw_city or not str(raw_city).strip():
        return "未知"
    s = str(raw_city).strip()
    if "·" in s:
        parts = [p.strip() for p in s.split("·") if p.strip()]
        s = parts[-1] if parts else s
    return DISTRICT_TO_CITY.get(s, s + "市" if s in CN_CITY_SHORT_NAMES else s)


def normalize_cities(parts: list[str]) -> tuple[list[str], str]:
    cities = list(dict.fromkeys(c for c in map(normalize_city, parts) if c and c != "未知"))
    return cities, (cities[0] if cities else "未知")

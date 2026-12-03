from decimal import Decimal

SOURCE = "https://data.gov.tw/dataset/112848"
BOUNDARY_SOURCE = "https://maps.nlsc.gov.tw/pro/download.jsp"
LIMITATION = "250 公尺網格資料，反映資料集中的表土分析概況；採樣日期未確認，不能取代現場採樣。"
ELEMENTS = dict(CA="鈣", MG="鎂", NA="鈉", K="鉀", MN="錳", P="磷", FE="鐵", CU="銅", ZN="鋅", B="硼")
FIELDS = {
    "CEC": ("陽離子交換量", "發布頁未說明", "待確認"),
    "pH_H2O": ("土壤 pH（水）", "依欄名為水法，比例待確認", "無量綱"),
    "pH_CACL2": ("土壤 pH（氯化鈣）", "依欄名為氯化鈣法，濃度與比例待確認", "無量綱"),
    "OM_OMU": ("有機質", "待確認", "待確認"),
    "OM_WATER": ("有機質相關欄位 OM_WATER", "欄義及方法待確認", "待確認"),
}
for key in ("CA", "MG", "NA", "K", "ION", "MN", "CA_MG"):
    label = {"ION": "NH4_ION（欄義待確認）", "CA_MG": "鈣鎂比"}.get(key, ELEMENTS.get(key))
    method = "待確認" if key == "ION" else "1 M 醋酸銨萃取"
    FIELDS[f"NH4_{key}"] = (label, method, "待確認")
for key in ("P", "K", "CA", "MG", "FE", "MN", "CU", "ZN", "B"):
    FIELDS[f"M3_{key}"] = (ELEMENTS[key], "孟立克三號萃取", "待確認")


def parse_measurement(token):
    if not token.strip() or set(token.strip()) == {"*"}:
        return None, None, "missing"
    value = Decimal(token)
    if not value.is_finite():
        raise ValueError(f"非有限 DBF 數值 {token!r}")
    exact = format(value, "f")
    if not value:
        return exact, None, "zero_unverified"
    number = float(value)
    if Decimal(str(number)) != value:
        raise ValueError(f"JSON 數字無法無損往返 {token!r}")
    return exact, number, "reported"

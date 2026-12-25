"""EXIF 元数据抽取：把相机、时间、GPS、拍摄参数整理成提示词可用的键值。

为什么单独成文件：标签表与字节解码规则和流水线无关，塞进 agent.py 会把那个文件
顶过 800 行。这里只做纯解析，不做任何判定；读不到就返回空 dict。
"""
from __future__ import annotations

from io import BytesIO

from PIL import Image

_EXIF_IFD = 0x8769
_GPS_IFD = 0x8825

# 根 IFD 里的文本标签。MakerNote(0x927C) 是厂商私有二进制，跳过。
_ROOT_TEXT = {
    0x010E: "image_description",
    0x010F: "camera_make",
    0x0110: "camera_model",
    0x0131: "software",
    0x0132: "datetime",
    0x013B: "artist",
    0x8298: "copyright",
}
# Exif 子 IFD 里的文本标签
_SUB_TEXT = {
    0x9003: "datetime_original",
    0x9286: "user_comment",
    0xA434: "lens_model",
}
# Windows 写入的 XP* 标签，值是 UTF-16LE
_XP_TEXT = {
    0x9C9C: "xp_comment",
    0x9C9D: "xp_keywords",
    0x9C9E: "xp_subject",
}

_ORIENTATION = {
    1: "正常", 2: "水平镜像", 3: "旋转 180°", 4: "垂直镜像",
    5: "转置", 6: "顺时针 90°", 7: "转置", 8: "逆时针 90°",
}

MAX_VALUE_CHARS = 120  # 提示词只留一句，防止异常长注释占满上下文


def _bytes_to_str(raw: bytes) -> str:
    """EXIF 字节串的编码不统一：先剥 UserComment 的字符集前缀，再按 BOM / UTF-8 / GBK 试。"""
    for prefix, enc in ((b"ASCII\x00\x00\x00", "ascii"),
                        (b"UNICODE\x00", "utf-16-le"),
                        (b"JIS\x00\x00\x00\x00\x00", "")):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            if enc:
                return raw.decode(enc, "ignore")
            break
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "ignore")
    for enc in ("utf-8", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def _text(v) -> str:
    """任意文本标签；截断到 MAX_VALUE_CHARS，避免异常长注释占满提示词。"""
    if v is None:
        return ""
    out = _bytes_to_str(bytes(v)) if isinstance(v, (bytes, bytearray)) else str(v)
    return out.replace("\x00", "").strip()[:MAX_VALUE_CHARS]


def _text16(v) -> str:
    """Windows 的 XP* 标签固定是 UCS-2 LE，不能当 UTF-8 解。"""
    if isinstance(v, (bytes, bytearray)):
        raw = bytes(v)
        enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-16-le"
        return raw.decode(enc, "ignore").strip("\x00 ")[:MAX_VALUE_CHARS]
    return _text(v)



def _num(v) -> float | None:
    if isinstance(v, tuple) and len(v) == 2:  # 未归一的 (分子, 分母)
        try:
            return float(v[0]) / float(v[1])
        except (TypeError, ValueError, ZeroDivisionError):
            return None
    try:
        return float(v)
    except (TypeError, ValueError, ZeroDivisionError):
        # 分母为 0 的 rational（没定位的照片会写成 0/0）算「没有这个字段」
        return None


def _dms(v, ref) -> float | None:
    """GPS 的 (度, 分, 秒) → 十进制度；南纬 / 西经取负。"""
    try:
        d, m, s = (_num(x) for x in v)
    except (TypeError, ValueError):
        return None
    if d is None:  # 度都读不出来就是没定位，别拿 0 度去拼一个假坐标
        return None
    out = d + (m or 0.0) / 60 + (s or 0.0) / 3600
    return round(-out if str(ref).strip().upper() in ("S", "W") else out, 6)


def _exposure(v) -> str:
    n = _num(v)
    if not n:
        return ""
    return f"1/{round(1 / n)} s" if 0 < n < 1 else f"{n:g} s"


def _put(info: dict, key: str, val) -> None:
    if val not in (None, ""):
        info[key] = val


def read_exif(raw: bytes) -> dict:
    """读 EXIF：相机、时间、GPS、拍摄参数。很多手机照片直接带坐标。"""
    try:
        exif = Image.open(BytesIO(raw)).getexif()
    except Exception:
        return {}
    if not exif:
        return {}

    try:
        sub = exif.get_ifd(_EXIF_IFD) or {}
    except Exception:
        sub = {}
    try:
        gps = exif.get_ifd(_GPS_IFD) or {}
    except Exception:
        gps = {}

    info: dict = {}
    for tag, key in _ROOT_TEXT.items():
        _put(info, key, _text(exif.get(tag)))
    for tag, key in _SUB_TEXT.items():
        _put(info, key, _text(sub.get(tag)))
    for tag, key in _XP_TEXT.items():
        _put(info, key, _text16(exif.get(tag)))

    _put(info, "orientation", _ORIENTATION.get(exif.get(0x0112)))
    _put(info, "iso", _num(sub.get(0x8827)))
    _put(info, "exposure_time", _exposure(sub.get(0x829A)))
    f_number = _num(sub.get(0x829D))
    _put(info, "f_number", f"f/{f_number:g}" if f_number else "")
    focal = _num(sub.get(0x920A))
    _put(info, "focal_length", f"{focal:g} mm" if focal else "")
    flash = sub.get(0x9209)
    if flash is not None:
        _put(info, "flash", "闪光" if int(flash) & 1 else "未闪光")

    # GPS 子 IFD
    _put(info, "gps_lat", _dms(gps.get(2), gps.get(1, "N")))
    _put(info, "gps_lng", _dms(gps.get(4), gps.get(3, "E")))
    altitude = _num(gps.get(6))
    if altitude is not None:
        if str(gps.get(5, 0)).strip() == "1":
            altitude = -altitude
        _put(info, "gps_altitude", round(altitude, 1))
    _put(info, "gps_date_stamp", _text(gps.get(0x1D)))
    stamp = gps.get(0x07)
    if stamp:
        try:
            _put(info, "gps_time_stamp",
                 ":".join(f"{int(_num(x) or 0):02d}" for x in stamp))
        except (TypeError, ValueError):
            pass
    direction = _num(gps.get(0x11))
    _put(info, "gps_img_direction", round(direction, 1) if direction is not None else "")
    _put(info, "gps_processing_method", _text(gps.get(0x1B)))
    _put(info, "gps_area_information", _text(gps.get(0x1C)))
    return info

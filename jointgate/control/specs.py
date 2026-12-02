"""参数规范版本：把时长参数的单位写法与缺省口径固定到具体授权。

每一份申请在提交时钉住一个参数规范版本；规范只解释它被登记后、且明确或默认
选中它的授权。旧规范（内置 ``capacity-duration`` 第 1 版）保持“秒”和“未收窄即
沿用开放窗上限”的历史含义，任何后续启用的新版都不会回溯改写旧授权。

规范把合作方传入的单位写法换算成账本内部统一的规范秒数；工单持久化的是换算后
的规范参数，因此领取失败后的重试、新工作器的重新领取和结果复核都得到同一计算。
"""

from ..values import (
    choice, human, ident, integer, json_bytes, json_value, object_value, refuse,
)
from . import directory, limits

FAMILY = "capacity-duration"
OPERATION = "check-capacity"
CANONICAL_UNIT = "seconds"
CANONICAL_MIN = 1
CANONICAL_MAX = 86400

# 可登记的时长单位及其到规范秒的换算因子。
UNIT_FACTORS = {"seconds": 1, "minutes": 60, "hours": 3600}
UNIT_LABELS = {"seconds": "秒", "minutes": "分钟", "hours": "小时"}
UNIT_ALIASES = {"second": "seconds", "minute": "minutes", "hour": "hours",
                "sec": "seconds", "min": "minutes"}

REGISTER_ACTIONS = frozenset({"register-spec", "publish-spec", "add-spec", "enable-spec"})
READ_ACTIONS = frozenset({"specs", "param-specs", "spec-list", "spec-state"})

LEGACY_CONVENTION = {
    "format": 1,
    "code": FAMILY,
    "revision": 1,
    "operation": OPERATION,
    "duration_parameter": "seconds",
    "canonical_parameter": CANONICAL_UNIT,
    "unit_factor": 1,
    # 工单输入允许的时长写法：线上参数名 -> 规范秒因子。
    "spellings": {"seconds": 1},
    # 申请 limits 中时长许可的写法：许可键 -> 规范秒因子。
    "limit_parameter": "max_seconds",
    "canonical_limit_key": "max_seconds",
    "limit_spellings": {"max_seconds": 1},
    # None 表示历史口径：申请未明确收窄时长上限时沿用开放窗声明的最大值。
    "default_limit_seconds": None,
    # None 表示历史口径：工单必须显式给出时长。
    "default_duration_seconds": None,
    "canonical_min": CANONICAL_MIN,
    "canonical_max": CANONICAL_MAX,
    "meaning": "旧规范：窗口时长以秒计；申请未明确指定时长上限时沿用开放窗允许的最大值。",
}


# ---------------------------------------------------------------------------
# 登记库读取
# ---------------------------------------------------------------------------

def row(db, code, revision):
    found = db.execute("SELECT * FROM param_specs WHERE code=? AND revision=?",
                       (ident(code, "参数规范"), integer(revision, "规范版本", 1, 10000))).fetchone()
    if found is None:
        refuse("spec_unknown", f"参数规范 {code}#{revision} 未登记或未启用")
    return found


def convention(db, code, revision):
    return json_value(row(db, code, revision)["convention"])


def current_row(db, code):
    found = db.execute("SELECT * FROM param_specs WHERE code=? AND current=1",
                       (ident(code, "参数规范"),)).fetchone()
    if found is None:
        refuse("spec_unknown", "该参数规范族没有可用于新申请的启用版本")
    return found


def for_grant(db, grant):
    """返回申请钉住的 (登记行, 规范约定)；未使用版本化规范的操作返回 (None, None)。"""
    code, revision = grant["spec_code"], grant["spec_revision"]
    if code is None:
        return None, None
    found = row(db, code, revision)
    if found["status"] != "enabled":
        refuse("spec_retired", f"申请所钉参数规范 {code}#{revision} 已停用")
    return found, json_value(found["convention"])


def fact(code, revision):
    if code is None:
        return None
    return {"code": code, "revision": int(revision)}


def brief(db, code, revision):
    """回执/状态里携带的不可变含义绑定（不含 current 等会随后续版本变化的状态）。"""
    if code is None:
        return None
    conv = convention(db, code, revision)
    return {"code": conv["code"], "revision": conv["revision"], "operation": conv["operation"],
            "unit": conv["duration_parameter"], "canonical_unit": conv["canonical_parameter"],
            "factor": conv["unit_factor"]}


def view(db, code, revision):
    found = row(db, code, revision)
    return serialize(found)


def serialize(found):
    return {"code": found["code"], "revision": found["revision"], "operation": found["operation"],
            "status": found["status"], "current": bool(found["current"]),
            "actor": found["actor"], "actor_org": found["actor_org"], "registered": found["registered"],
            "note": found["note"] if "note" in found.keys() else None,
            "convention": json_value(found["convention"])}


def listing(db, peer, now, raw, journal=None):
    object_value(raw, optional=("operation", "code"))
    if "operation" in raw:
        choice(raw["operation"], tuple(limits.KEYS), "联调操作")
    if "code" in raw:
        ident(raw["code"], "参数规范")
    conditions, values = [], []
    if "operation" in raw:
        conditions.append("operation=?")
        values.append(raw["operation"])
    if "code" in raw:
        conditions.append("code=?")
        values.append(raw["code"])
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    rows = db.execute(f"SELECT * FROM param_specs{where} ORDER BY code,revision", values).fetchall()
    families = {}
    for one in rows:
        families.setdefault(one["code"], []).append(one["revision"])
    current = {}
    for code in families:
        active = db.execute("SELECT revision FROM param_specs WHERE code=? AND current=1", (code,)).fetchone()
        current[code] = active["revision"] if active else None
    return {"items": [serialize(one) for one in rows],
            "families": [{"code": code, "revisions": revisions, "current": current[code]}
                         for code, revisions in families.items()]}


# ---------------------------------------------------------------------------
# 登记并启用新版本
# ---------------------------------------------------------------------------

def _token(raw, names, default=None):
    for name in names:
        if name in raw and raw[name] is not None:
            return raw[name]
    return default


def _unit(token, label="时长单位"):
    if type(token) is not str:
        refuse("value", f"{label}须是单位标识")
    key = UNIT_ALIASES.get(token.strip().lower(), token.strip().lower())
    return choice(key, tuple(UNIT_FACTORS), label)


def _parse_aliases(raw, primary):
    aliases = {}
    given = raw.get("aliases", raw.get("spellings", []))
    if given is None:
        given = []
    if type(given) is dict:
        for name, factor in given.items():
            unit = _unit(name)
            if integer(factor, "单位换算因子", 1, CANONICAL_MAX) != UNIT_FACTORS[unit]:
                refuse("value", "单位换算因子与登记单位不一致")
            aliases[unit] = UNIT_FACTORS[unit]
    elif type(given) is list:
        if len(given) > 4:
            refuse("value", "别名写法过多")
        for token in given:
            unit = _unit(token, "别名单位")
            aliases[unit] = UNIT_FACTORS[unit]
    else:
        refuse("shape", "别名写法须是列表或对象")
    aliases.pop(primary, None)
    return aliases


def _parse_default_limit(raw, primary_factor):
    canonical = _token(raw, ("default_limit_seconds", "default_max_seconds",
                             "tight_default_seconds", "default_limit_canonical"))
    if canonical is not None:
        return integer(canonical, "新版缺省时长许可", CANONICAL_MIN, CANONICAL_MAX)
    wire = _token(raw, ("default_limit", "default_max", "default_max_minutes",
                        "default_duration_limit"))
    if wire is not None:
        return integer(wire, "新版缺省时长许可", 1, CANONICAL_MAX) * primary_factor
    # 未显式给出时采用收紧后的默认：主单位 10 个单位（分钟即 600 规范秒）。
    return 10 * primary_factor


def _parse_default_duration(raw, primary_factor):
    canonical = _token(raw, ("default_duration_seconds", "default_input_seconds"))
    if canonical is not None:
        return integer(canonical, "缺省窗口时长", CANONICAL_MIN, CANONICAL_MAX)
    wire = _token(raw, ("default_duration", "default_window"))
    if wire is not None:
        return integer(wire, "缺省窗口时长", 1, CANONICAL_MAX) * primary_factor
    return None


def build_convention(raw):
    if type(raw) is not dict:
        refuse("shape", "参数规范正文须是对象")
    code = ident(_token(raw, ("spec", "code", "family", "spec_code"), FAMILY), "参数规范族")
    operation = choice(_token(raw, ("operation",), OPERATION), tuple(limits.KEYS), "联调操作")
    if operation != OPERATION:
        refuse("operation", "当前参数规范版本机制只覆盖 check-capacity 的时长参数")
    primary = _unit(_token(raw, ("unit", "duration_unit", "time_unit", "wire_unit"), "minutes"))
    factor = UNIT_FACTORS[primary]
    aliases = _parse_aliases(raw, primary)
    reason = _token(raw, ("note", "reason", "description"))
    if reason is not None:
        reason = human(reason, "规范说明")
    default_limit = _parse_default_limit(raw, factor)
    if default_limit > CANONICAL_MAX:
        refuse("value", "新版缺省时长许可超出可计算范围")
    default_duration = _parse_default_duration(raw, factor)
    spellings = {primary: factor}
    spellings.update(aliases)
    limit_spellings = {f"max_{primary}": factor}
    for unit, unit_factor in aliases.items():
        limit_spellings[f"max_{unit}"] = unit_factor
    convention = {
        "format": 1, "code": code, "revision": None, "operation": operation,
        "duration_parameter": primary, "canonical_parameter": CANONICAL_UNIT,
        "unit_factor": factor, "spellings": dict(sorted(spellings.items())),
        "limit_parameter": f"max_{primary}", "canonical_limit_key": "max_seconds",
        "limit_spellings": dict(sorted(limit_spellings.items())),
        "default_limit_seconds": default_limit,
        "default_duration_seconds": default_duration,
        "canonical_min": CANONICAL_MIN, "canonical_max": CANONICAL_MAX,
        "meaning": (f"新版规范：时长以{UNIT_LABELS[primary]}（线上参数名 {primary}，"
                    f"1 {UNIT_LABELS[primary]}={factor} 规范秒）计；未明确指定时长许可时"
                    f"缺省上限为 {default_limit} 秒。"),
    }
    return code, convention, reason


def register_core(db, now, raw, actor, actor_org, journal):
    code, convention, reason = build_convention(raw)
    revision = db.execute("SELECT COALESCE(MAX(revision),0)+1 FROM param_specs WHERE code=?",
                          (code,)).fetchone()[0]
    convention["revision"] = revision
    db.execute("UPDATE param_specs SET current=0 WHERE code=? AND current=1", (code,))
    db.execute("""INSERT INTO param_specs
                  (code,revision,operation,status,current,convention,actor,actor_org,registered,note)
                  VALUES(?,?,?, 'enabled',1,?,?,?,?,?)""",
               (code, revision, convention["operation"], json_bytes(convention),
                actor, actor_org, now, reason))
    facts = {"code": code, "revision": revision, "operation": convention["operation"],
             "convention": convention}
    if reason:
        facts["reason"] = reason
    journal.record(db, now, actor, "spec-registered", f"{code}#{revision}", facts)
    return {"spec": code, "revision": revision, "status": "enabled", "current": True,
            "convention": convention}


def register(db, peer, now, raw, journal):
    directory.role(peer, "steward")
    return register_core(db, now, raw, peer.code, peer.org, journal)


def register_local(db, now, raw, journal):
    return register_core(db, now, raw, "operator", _token(raw, ("org", "actor_org")), journal)


# ---------------------------------------------------------------------------
# 申请 limits 的版本化缺省口径
# ---------------------------------------------------------------------------

def resolve_grant_limits(conv, operation, ceiling, raw):
    """按申请钉住的规范把收窄正文解析为全量规范 limits。

    非时长操作或无规范版本时，与 ``limits.narrow`` 完全一致（历史行为）。
    """
    if operation != OPERATION or conv is None:
        return limits.narrow(operation, ceiling, raw)
    if type(raw) is not dict:
        refuse("shape", "许可收窄正文须是 JSON 对象")
    duration_keys = conv["limit_spellings"]
    allowed = set(limits.KEYS[operation]) | set(duration_keys)
    extra = set(raw) - allowed
    if extra:
        refuse("shape", "许可字段含该规范未登记的参数写法")

    output = {}
    if "cells" in raw:
        output["cells"] = limits.unique(raw["cells"], lambda value: choice(value, ceiling["cells"], "工序单元"))
    else:
        output["cells"] = list(ceiling["cells"])
    if "max_units" in raw:
        output["max_units"] = integer(raw["max_units"], "最大工作件数", 1, ceiling["max_units"])
    else:
        output["max_units"] = ceiling["max_units"]

    provided = [(key, raw[key], factor) for key, factor in duration_keys.items() if key in raw]
    if len(provided) > 1:
        refuse("shape", "时长许可同时使用了新旧单位写法，须只保留一种")
    if provided:
        key, value, factor = provided[0]
        wire = integer(value, key, 1, CANONICAL_MAX)
        canonical = wire * factor
        integer(canonical, "max_seconds", CANONICAL_MIN, ceiling["max_seconds"])
        output["max_seconds"] = canonical
    else:
        default = conv.get("default_limit_seconds")
        if default is None:
            # 旧规范口径：未明确收窄即沿用开放窗声明的最大值。
            output["max_seconds"] = ceiling["max_seconds"]
        else:
            output["max_seconds"] = min(
                integer(default, "规范缺省时长上限", CANONICAL_MIN, CANONICAL_MAX),
                ceiling["max_seconds"])
    return output


# ---------------------------------------------------------------------------
# 工单输入的版本化单位解释；输出永远是规范形状，供持久化与计算复用
# ---------------------------------------------------------------------------

def interpret_job_args(conv, adapter, operation, raw):
    if operation != OPERATION or conv is None:
        from ..execution import models
        return models.normalize(adapter, operation, raw), None
    if type(raw) is not dict:
        refuse("shape", "办理输入须是 JSON 对象")
    spellings = conv["spellings"]
    allowed = {"cell", "units"} | set(spellings)
    if {"cell", "units"} - set(raw):
        refuse("shape", "输入字段缺失或多余")
    extra = set(raw) - allowed
    if extra:
        refuse("shape", "输入含该规范未登记的时长写法")
    from ..execution import models
    cell = choice(raw["cell"], models.CELLS, "工序")
    units = integer(raw["units"], "工作件数", 1, 3600)
    hits = [(name, raw[name], factor) for name, factor in spellings.items() if name in raw]
    if len(hits) > 1:
        refuse("shape", "时长输入同时使用了多种单位写法")
    defaulted = False
    if hits:
        name, value, factor = hits[0]
        wire = integer(value, name, 1, CANONICAL_MAX)
        seconds = wire * factor
        integer(seconds, "窗口时长", conv["canonical_min"], conv["canonical_max"])
    else:
        default_seconds = conv.get("default_duration_seconds")
        if default_seconds is None:
            refuse("shape", "缺少窗口时长参数")
        seconds = integer(default_seconds, "规范缺省窗口时长",
                          conv["canonical_min"], conv["canonical_max"])
        defaulted = True
    canonical = models.normalize(adapter, operation,
                                 {"cell": cell, "units": units, "seconds": seconds})
    meaning = {"code": conv["code"], "revision": conv["revision"],
               "wire_parameter": hits[0][0] if hits else None,
               "wire_value": hits[0][1] if hits else None,
               "factor": hits[0][2] if hits else 1,
               "canonical_seconds": canonical["seconds"], "defaulted": defaulted}
    return canonical, meaning


def _window_duration_spellings(db):
    """开放窗 limits 接受的全部时长许可写法：内置单位加各已登记规范的写法。"""
    spellings = {"max_seconds": 1, "max_minutes": 60, "max_hours": 3600}
    for found in db.execute("SELECT convention FROM param_specs WHERE operation=?", (OPERATION,)):
        spellings.update(json_value(found["convention"]).get("limit_spellings", {}))
    return spellings


def narrow_window_capacity(db, raw):
    """开放窗的 check-capacity 上限解析：接受新旧单位写法，存储一律为规范秒。"""
    if type(raw) is not dict:
        refuse("shape", "开放窗 limits 中该操作的范围须是对象")
    spellings = _window_duration_spellings(db)
    allowed = set(limits.KEYS[OPERATION]) | set(spellings)
    extra = set(raw) - allowed
    if extra:
        refuse("shape", "开放窗 limits 含未登记的参数写法")
    ceiling = limits.defaults(OPERATION)
    output = {}
    if "cells" in raw:
        output["cells"] = limits.unique(raw["cells"], lambda value: choice(value, ceiling["cells"], "工序单元"))
    else:
        output["cells"] = list(ceiling["cells"])
    if "max_units" in raw:
        output["max_units"] = integer(raw["max_units"], "最大工作件数", 1, ceiling["max_units"])
    else:
        output["max_units"] = ceiling["max_units"]
    provided = [(key, raw[key], factor) for key, factor in spellings.items() if key in raw]
    if len(provided) > 1:
        refuse("shape", "开放窗时长上限同时使用了新旧单位写法，须只保留一种")
    if provided:
        key, value, factor = provided[0]
        wire = integer(value, key, 1, CANONICAL_MAX)
        canonical = wire * factor
        integer(canonical, "max_seconds", CANONICAL_MIN, ceiling["max_seconds"])
        output["max_seconds"] = canonical
    else:
        output["max_seconds"] = ceiling["max_seconds"]
    return output


def create_window_limits(db, raw, operations):
    """与 ``limits.create`` 同形，但时长操作按已登记规范接受单位写法并规范化。"""
    object_value(raw, optional=operations)
    declared = {}
    for operation in operations:
        body = raw.get(operation, {})
        if operation == OPERATION:
            declared[operation] = narrow_window_capacity(db, body)
        else:
            declared[operation] = limits.narrow(operation, limits.defaults(operation), body)
    return declared


def selection_for_request(db, operation, raw):
    """新申请选择哪个规范版本。

    未显式指定规范时，使用该操作规范族当前启用的版本（初始为内置旧版第 1 版，
    资源方启用新版后新申请自然落在新版）；显式给出 ``spec_revision`` 可钉住旧版。
    """
    if operation != OPERATION:
        return None, None
    code_token = _token(raw, ("spec", "spec_code", "parameter_spec", "family"), FAMILY)
    code = ident(code_token, "参数规范")
    revision_token = _token(raw, ("spec_revision", "revision", "spec_version", "version"))
    if revision_token is not None:
        found = row(db, code, revision_token)
        if found["status"] != "enabled":
            refuse("spec_retired", "所选参数规范版本已停用，不能用于新申请")
        return found, json_value(found["convention"])
    found = current_row(db, code)
    if found["status"] != "enabled":
        refuse("spec_retired", "当前参数规范版本已停用")
    return found, json_value(found["convention"])
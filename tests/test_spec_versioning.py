"""参数规范版本化：单位切换、缺省口径钉扎、旧授权延续与重新复核拦截。

整条链路用 check-capacity 合成操作验证：同一个数值 60，旧规范按秒解释
（窗口 60 秒，packing 单元只能供 30 件，60 件不可完成），新规范按分钟解释
（窗口 3600 秒，可供 2685 件，60 件可完成）。
"""

from jointgate.execution import worker

from support import Case

PACKING_60_OLD = {"cell": "packing", "units": 60, "seconds": 60}
PACKING_60_NEW_MINUTES = {"cell": "packing", "units": 60, "minutes": 60}


class SpecVersioning(Case):
    def open_cycle_window(self, code="cap-window", **change):
        self.gate.local("add-bench", {"bench": "cycle", "org": "lab", "adapter": "cycle-model",
                                      "title": "节拍与容量核对台", "parallel": 6})
        body = {"window": code, "bench": "cycle", "starts": self.start, "ends": self.start + 3600,
                "operations": ["check-capacity"], "quota": 8}
        return self.call("open-window", body | change, "keeper")

    def grant(self, code, **change):
        body = {"grant": code, "window": "cap-window", "operation": "check-capacity",
                "starts": self.now, "ends": self.now + 1800, "quota": 8,
                "purpose": "时长单位规范切换的合成核对"}
        return self.call("request-grant", body | change, "pilot")

    def approve_and_ticket(self, grant):
        self.trial.approve(grant)
        return self.trial.ticket(grant)

    def test_unit_switch_keeps_old_meaning_and_blocks_held_authorization(self):
        self.open_cycle_window()

        # 1) 变更前批准的旧授权：不传 spec、不传时长上限，按旧口径钉在 seconds/第 1 版。
        old_requested = self.grant("old-cap")
        self.assertEqual(old_requested["spec"], {"code": "capacity-duration", "revision": 1})
        self.assertEqual(old_requested["limits"],
                         {"cells": ["calibration", "inspection", "packing"],
                          "max_units": 3600, "max_seconds": 86400})
        old_ticket = self.approve_and_ticket("old-cap")

        # 最早的工单立即被旧工作器领取，手里是旧单位的规范输入；第二单留在排队。
        inflight = self.trial.reserve(old_ticket, "old-inflight", dict(PACKING_60_OLD))
        flight_agreement = self.claim("worker-old")
        self.assertEqual(flight_agreement["job"], inflight["number"])
        self.assertEqual(flight_agreement["generation"], 1)
        self.assertEqual(flight_agreement["args"]["seconds"], 60)
        queued = self.trial.reserve(old_ticket, "old-queued", dict(PACKING_60_OLD))
        wide = self.trial.reserve(old_ticket, "old-wide-ceiling",
                                  {"cell": "packing", "units": 60, "seconds": 4000})

        # 2) 资源方登记并启用新版：时长改用分钟，保留 seconds 别名，缺省上限收紧到 3600 秒。
        registered = self.call("register-spec", {
            "spec": "capacity-duration", "operation": "check-capacity",
            "unit": "minutes", "aliases": ["seconds"],
            "default_limit_seconds": 3600,
            "note": "窗口时长改用分钟，未明确指定时许可上限收紧到 60 分钟"}, "keeper")
        self.assertEqual(registered["revision"], 2)
        self.assertTrue(registered["current"])
        convention = registered["convention"]
        self.assertEqual(convention["spellings"], {"minutes": 60, "seconds": 1})
        self.assertEqual(convention["limit_spellings"],
                         {"max_minutes": 60, "max_seconds": 1})
        self.assertEqual(convention["default_limit_seconds"], 3600)

        catalog = self.call("specs", {})
        family = next(f for f in catalog["families"] if f["code"] == "capacity-duration")
        self.assertEqual(family["revisions"], [1, 2])
        self.assertEqual(family["current"], 2)
        local_page = self.gate.local("specs", {"code": "capacity-duration"})
        self.assertEqual([item["revision"] for item in local_page["items"]], [1, 2])

        # 3) 旧授权仍按旧含义：审批口径仍是第 1 版与 86400 秒上限，未被新缺省收紧。
        old_state = self.call("grant-state", {"grant": "old-cap"})
        self.assertEqual(old_state["spec"]["revision"], 1)
        self.assertEqual(old_state["limits"]["max_seconds"], 86400)
        self.assertIsNone(old_state["block"])
        # 新规范启用后，旧授权仍可办理旧写法的新占位（含超过新缺省 3600 的 4000 秒）。
        continued = self.trial.reserve(old_ticket, "old-continued", dict(PACKING_60_OLD))
        self.assertEqual(continued["spec"], {"code": "capacity-duration", "revision": 1})
        self.assertEqual(self.state(wide["number"])["state"], "reserved")

        # 4) 领取围栏超时后回收重试，旧工单保持同一含义。
        self.advance(16)
        # 第一次领取先回收并重新交给失联的在途单（第 2 代），参数仍是规范秒 60。
        rescued_flight = self.claim("worker-rescue-one")
        self.assertEqual(rescued_flight["job"], inflight["number"])
        self.assertEqual(rescued_flight["generation"], 2)
        self.assertEqual(rescued_flight["args"],
                         {"cell": "packing", "units": 60, "seconds": 60})
        with self.rejected("claim_stale"):
            self.finish(flight_agreement)
        self.finish(rescued_flight)
        flight_result = self.call("job-result", {"job": inflight["number"]})
        old_output = flight_result["data"]["output"]
        self.assertEqual(old_output["window_seconds"], 60)
        self.assertEqual(old_output["units_available"], 30)
        self.assertFalse(old_output["can_finish"])
        self.assertEqual(old_output["deficit"], 30)
        self.assertEqual(old_output["need_seconds"], 97)
        self.assertEqual(flight_result["spec"]["unit"], "seconds")
        self.assertEqual(flight_result["spec"]["factor"], 1)
        self.assertEqual(flight_result["meaning"],
                         {"code": "capacity-duration", "revision": 1,
                          "wire_parameter": "seconds", "wire_value": 60, "factor": 1,
                          "canonical_seconds": 60, "defaulted": False})
        trace = self.gate.local("trace-job", {"job": inflight["number"]})
        self.assertEqual([a["outcome"] for a in trace["attempts"]], ["claim_expired", "done"])
        self.assertEqual(trace["spec"]["revision"], 1)
        self.assertEqual(trace["job"]["meaning"]["canonical_seconds"], 60)

        # 排队的旧工单随后被新工作器领取，解释与结果完全相同。
        rescued_queue = self.claim("worker-rescue-two")
        self.assertEqual(rescued_queue["job"], queued["number"])
        self.assertEqual(rescued_queue["args"]["seconds"], 60)
        self.finish(rescued_queue)
        queue_result = self.call("job-result", {"job": queued["number"]})
        self.assertEqual(queue_result["data"]["output"]["units_available"], 30)

        # 旧回执可查、可验，并固定体现旧规范含义；重复开具内容不变。
        old_receipt = self.call("job-receipt", {"job": inflight["number"]})
        self.assertEqual(old_receipt["receipt"]["spec"],
                         {"code": "capacity-duration", "revision": 1, "operation": "check-capacity",
                          "unit": "seconds", "canonical_unit": "seconds", "factor": 1})
        self.assertTrue(self.gate.local("verify-receipt", old_receipt)["valid"])
        self.assertEqual(self.call("job-receipt", {"job": inflight["number"]}), old_receipt)

        # 清理其余旧工单：宽上限单合作方取消，启用后补的单由工作器按旧含义完成。
        self.call("cancel-job", {"job": wide["number"]})
        self.assertEqual(self.state(wide["number"])["failure"], "partner_canceled")
        worker.once(self.gate, "old-finisher", "cycle")
        self.assertEqual(self.state(continued["number"])["state"], "done")

        # 5) 值班方明确把另一项旧口径授权（显式钉在第 1 版）交回重新复核：
        #    新占位与在途提交同时受限。
        held_requested = self.grant("held-cap", spec="capacity-duration", spec_revision=1)
        self.assertEqual(held_requested["spec"], {"code": "capacity-duration", "revision": 1})
        held_ticket = self.approve_and_ticket("held-cap")
        held_a = self.trial.reserve(held_ticket, "held-inflight", dict(PACKING_60_OLD))
        held_b = self.trial.reserve(held_ticket, "held-queued", dict(PACKING_60_OLD))
        held_agreement = self.gate.local("claim", {"worker": "held-worker", "bench": "cycle"})["claim"]
        self.assertEqual(held_agreement["job"], held_a["number"])

        hold = self.call("rereview-grant",
                         {"grant": "held-cap", "reason": "单位规范变更，旧口径授权须按新版重新复核"}, "keeper")
        self.assertTrue(hold["changed"])
        self.assertEqual(hold["block"], "rereview_required")
        self.assertEqual(self.state(held_a["number"])["state"], "stopped")
        self.assertEqual(self.state(held_a["number"])["failure"], "rereview_required")
        self.assertEqual(self.state(held_b["number"])["state"], "stopped")
        self.assertEqual(self.state(held_b["number"])["failure"], "rereview_required")

        with self.rejected("rereview_required"):
            self.trial.reserve(held_ticket, "held-new-placeholder", dict(PACKING_60_OLD))
        with self.rejected("claim_stale"):
            self.finish(held_agreement)
        with self.rejected("rereview_required"):
            self.call("job-result", {"job": held_a["number"]})

        # 标记幂等；资源机构以外的 steward 无权标记。
        again = self.call("rereview-grant",
                          {"grant": "held-cap", "reason": "重复提交同一复核要求"}, "keeper")
        self.assertFalse(again["changed"])
        self.trial.add("other-keeper", "factory", "steward")
        with self.rejected("unknown"):
            self.call("rereview-grant",
                      {"grant": "held-cap", "reason": "外机构值班员尝试标记"}, "other-keeper")
        held_state = self.call("grant-state", {"grant": "held-cap"})
        self.assertEqual(held_state["block"], "rereview_required")
        self.assertEqual(held_state["rereview"]["by"], "keeper")
        held_receipt = self.call("job-receipt", {"job": held_a["number"]})
        self.assertEqual(held_receipt["receipt"]["status"], "stopped")
        self.assertEqual(held_receipt["receipt"]["spec"]["revision"], 1)
        self.assertTrue(self.gate.local("verify-receipt", held_receipt)["valid"])

        # 6) 合作方按新版申请：显式选择 capacity-duration 族的当前第 2 版，
        #    未指定时长上限时采用收紧后的 3600 秒缺省。
        new_requested = self.grant("new-cap", spec="capacity-duration")
        self.assertEqual(new_requested["spec"], {"code": "capacity-duration", "revision": 2})
        self.assertEqual(new_requested["limits"]["max_seconds"], 3600)
        new_ticket = self.approve_and_ticket("new-cap")

        # 同样的数值 60，这次单位是分钟 -> 规范 3600 秒，恰好落在新缺省上限内。
        new_job = self.trial.reserve(new_ticket, "new-unit-60", dict(PACKING_60_NEW_MINUTES))
        self.assertEqual(new_job["spec"], {"code": "capacity-duration", "revision": 2})
        self.assertEqual(new_job["meaning"],
                         {"code": "capacity-duration", "revision": 2,
                          "wire_parameter": "minutes", "wire_value": 60, "factor": 60,
                          "canonical_seconds": 3600, "defaulted": False})
        worker.once(self.gate, "new-unit-worker", "cycle")
        new_result = self.call("job-result", {"job": new_job["number"]})
        new_output = new_result["data"]["output"]
        self.assertEqual(new_output["window_seconds"], 3600)
        self.assertTrue(new_output["can_finish"])
        self.assertEqual(new_output["units_available"], 2685)
        self.assertEqual(new_output["deficit"], 0)
        self.assertEqual(new_output["need_seconds"], 97)
        self.assertEqual(new_result["spec"],
                         {"code": "capacity-duration", "revision": 2, "operation": "check-capacity",
                          "unit": "minutes", "canonical_unit": "seconds", "factor": 60})

        # 新旧两种写法在新版授权下同时被接受：seconds 别名按 1 因子换算到同一规范值。
        alias_job = self.trial.reserve(new_ticket, "new-alias-seconds",
                                       {"cell": "packing", "units": 60, "seconds": 3600})
        self.assertEqual(alias_job["meaning"]["wire_parameter"], "seconds")
        self.assertEqual(alias_job["meaning"]["canonical_seconds"], 3600)
        worker.drain(self.gate, "alias-drainer", 5, "cycle")
        self.assertEqual(self.state(alias_job["number"])["state"], "done")
        alias_output = self.call("job-result", {"job": alias_job["number"]})["data"]["output"]
        self.assertEqual(alias_output["units_available"], new_output["units_available"])

        new_receipt = self.call("job-receipt", {"job": new_job["number"]})
        self.assertEqual(new_receipt["receipt"]["spec"]["unit"], "minutes")
        self.assertEqual(new_receipt["receipt"]["spec"]["factor"], 60)
        self.assertTrue(self.gate.local("verify-receipt", new_receipt)["valid"])

        # 7) 另一规范族演示“可选时长参数缺省按所钉版本确定”：工单省略时长，
        #    系统采用该版本登记的缺省 300 规范秒，而不是任何其他版本的默认。
        self.call("register-spec", {
            "spec": "window-default", "unit": "minutes",
            "default_limit_seconds": 7200, "default_duration_seconds": 300,
            "note": "省略窗口时长时使用规范自带缺省"}, "keeper")
        default_requested = self.grant("default-cap", spec="window-default")
        self.assertEqual(default_requested["spec"], {"code": "window-default", "revision": 1})
        self.assertEqual(default_requested["limits"]["max_seconds"], 7200)
        default_ticket = self.approve_and_ticket("default-cap")
        default_job = self.trial.reserve(default_ticket, "default-duration",
                                         {"cell": "packing", "units": 10})
        self.assertTrue(default_job["meaning"]["defaulted"])
        self.assertEqual(default_job["meaning"]["canonical_seconds"], 300)
        worker.once(self.gate, "default-worker", "cycle")
        default_output = self.call("job-result", {"job": default_job["number"]})["data"]["output"]
        self.assertEqual(default_output["window_seconds"], 300)
        self.assertTrue(default_output["can_finish"])

        # 8) 合作方从正常列表入口也能看到每项工作实际采用的规范。
        listed = self.call("job-list", {"state": "done", "limit": 50})
        by_call = {item["call"]: item for item in listed["items"]}
        self.assertEqual(by_call["old-queued"]["spec"]["revision"], 1)
        self.assertEqual(by_call["old-inflight"]["spec"]["revision"], 1)
        self.assertEqual(by_call["new-unit-60"]["spec"]["revision"], 2)
        self.assertEqual(by_call["default-duration"]["meaning"]["canonical_seconds"], 300)

        report = self.gate.local("inspect", {})
        self.assertTrue(report["ok"], report.get("findings"))
        self.assertEqual(report["counts"]["param_specs"], 3)

    def test_omitted_spec_follows_active_version_but_explicit_v1_keeps_old_writing(self):
        self.open_cycle_window()
        self.call("register-spec", {"spec": "capacity-duration", "unit": "minutes",
                                   "aliases": ["seconds"], "default_limit_seconds": 3600}, "keeper")
        # 启用新版后不传 spec 的新申请落在当前第 2 版，缺省许可已收紧。
        auto = self.grant("auto-cap")
        self.assertEqual(auto["spec"], {"code": "capacity-duration", "revision": 2})
        self.assertEqual(auto["limits"]["max_seconds"], 3600)
        # 显式钉住第 1 版的授权仍按旧口径：上限 86400，且不接受 minutes 写法。
        old = self.grant("pinned-old", spec="capacity-duration", spec_revision=1)
        self.assertEqual(old["spec"], {"code": "capacity-duration", "revision": 1})
        self.assertEqual(old["limits"]["max_seconds"], 86400)
        ticket_old = self.approve_and_ticket("pinned-old")
        job = self.trial.reserve(ticket_old, "pinned-seconds",
                                 {"cell": "packing", "units": 1, "seconds": 10})
        self.assertEqual(job["meaning"]["revision"], 1)
        self.assertEqual(job["meaning"]["canonical_seconds"], 10)
        with self.rejected("shape"):
            self.trial.reserve(ticket_old, "pinned-minutes",
                               {"cell": "packing", "units": 1, "minutes": 1})
        report = self.gate.local("inspect", {})
        self.assertTrue(report["ok"], report.get("findings"))

    def test_window_limits_accept_new_unit_spelling_and_canonicalize(self):
        self.gate.local("add-bench", {"bench": "cycle", "org": "lab", "adapter": "cycle-model",
                                      "title": "节拍台", "parallel": 2})
        self.call("register-spec", {"spec": "capacity-duration", "unit": "minutes",
                                   "aliases": ["seconds"], "default_limit_seconds": 3600}, "keeper")
        opened = self.call("open-window", {
            "window": "minute-window", "bench": "cycle", "starts": self.start,
            "ends": self.start + 3600, "operations": ["check-capacity"], "quota": 4,
            "limits": {"check-capacity": {"cells": ["packing"], "max_units": 60,
                                          "max_minutes": 120}}}, "keeper")
        ceiling = opened["limits"]["check-capacity"]
        self.assertEqual(ceiling, {"cells": ["packing"], "max_units": 60, "max_seconds": 7200})
        # 申请按新版且不指定时长上限：规范缺省 3600 与窗上限 7200 取小。
        requested = self.call("request-grant", {"grant": "minute-cap", "window": "minute-window",
                              "operation": "check-capacity", "starts": self.now,
                              "ends": self.now + 1800, "quota": 4, "purpose": "窗口分钟写法",
                              "spec": "capacity-duration"}, "pilot")
        self.assertEqual(requested["limits"]["max_seconds"], 3600)
        # 超过内置可计算上限的写法被拒（1441 分钟 = 86460 秒 > 86400）。
        with self.rejected("value"):
            self.call("open-window", {
                "window": "bad-minute-window", "bench": "cycle", "starts": self.start,
                "ends": self.start + 3600, "operations": ["check-capacity"], "quota": 4,
                "limits": {"check-capacity": {"max_minutes": 1441}}}, "keeper")
        self.assertTrue(self.gate.local("inspect", {})["ok"])


class SpecRegistryEntry(Case):
    def test_local_registration_and_action_aliases_are_consistent(self):
        self.gate.local("add-bench", {"bench": "cycle", "org": "lab", "adapter": "cycle-model",
                                      "title": "节拍台", "parallel": 2})
        registered = self.gate.local("publish-spec", {
            "spec": "alias-family", "unit": "hour", "aliases": ["minutes"],
            "default_limit": 5, "note": "本机登记别名入口"})
        self.assertEqual(registered["revision"], 1)
        self.assertEqual(registered["convention"]["unit_factor"], 3600)
        self.assertEqual(registered["convention"]["default_limit_seconds"], 18000)
        page = self.gate.local("spec-state", {"operation": "check-capacity"})
        self.assertIn("alias-family", [item["code"] for item in page["items"]])
        # 同一族重复登记生成不可变的下一版本并切换 current。
        second = self.gate.local("add-spec", {"spec": "alias-family", "unit": "minutes"})
        self.assertEqual(second["revision"], 2)
        page = self.gate.local("param-specs", {"code": "alias-family"})
        self.assertEqual([item["revision"] for item in page["items"]], [1, 2])
        self.assertEqual(next(f for f in page["families"] if f["code"] == "alias-family")["current"], 2)
        report = self.gate.local("inspect", {})
        self.assertTrue(report["ok"], report.get("findings"))

    def test_unknown_spec_version_and_bad_unit_are_refused(self):
        self.gate.local("add-bench", {"bench": "cycle", "org": "lab", "adapter": "cycle-model",
                                      "title": "节拍台", "parallel": 2})
        self.trial.window("cap-window", bench="cycle", operations=["check-capacity"])
        # 申请在提交时即因规范版本不存在被拒，不会留下申请行。
        ghost = {"grant": "ghost-cap", "window": "cap-window", "operation": "check-capacity",
                 "starts": self.now, "ends": self.now + 300, "quota": 4, "purpose": "幽灵规范",
                 "spec": "missing-family", "spec_revision": 9}
        with self.rejected("spec_unknown"):
            self.call("request-grant", ghost, "pilot")
        with self.rejected("value"):
            self.call("register-spec", {"spec": "bad-unit", "unit": "lightyears"}, "keeper")
        with self.rejected("role"):
            self.call("register-spec", {"spec": "x", "unit": "minutes"}, "pilot")
        self.assertTrue(self.gate.local("inspect", {})["ok"])

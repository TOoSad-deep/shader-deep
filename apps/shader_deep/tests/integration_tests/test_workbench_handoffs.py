"""离线工作台的报告登记、来源绑定与跨标签页同步回归."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from playwright.sync_api import Page, expect, sync_playwright

from shader_deep.infrastructure.storage.observation_package import read_observation_package
from tests.unit_tests.fixtures._planning_fixture import planning_report

WORKBENCH = Path(__file__).resolve().parents[2] / "docs/prototypes/workbench.html"
REQUEST = "复现两个圆及交叠外观"


class WorkbenchHandoffTests(TestCase):
    def setUp(self) -> None:
        browser = self.enterContext(sync_playwright()).chromium.launch(chromium_sandbox=True)
        self.addCleanup(browser.close)
        self.context = browser.new_context(offline=True)
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.page.goto(WORKBENCH.as_uri())
        expect(self.page.locator("#storage-status")).to_contain_text("已保存")
        root = Path(self.enterContext(TemporaryDirectory()))
        self.plan = planning_report(root)
        self.observation = root / "observations"

    def new_task(self, target: str) -> None:
        self.page.locator('.top [data-page="new"]').click()
        self.page.locator(f'[data-target="{target}"]').click()

    def submit(self, title: str) -> str:
        self.page.locator("#f-name").fill(title)
        self.page.locator('#launch-form button[type="submit"]').click()
        expect(self.page.locator("h1")).to_have_text(title)
        expect(self.page.locator("#storage-status")).to_contain_text("已保存")
        return self.page.locator("#run-picker").input_value()

    def create_planning(self, request: str = REQUEST, *, width: int = 40, height: int = 30, time: float = 1.5) -> str:
        self.new_task("planning")
        self.page.locator('[data-upload="observation"]').set_input_files(self.observation)
        expect(self.page.locator(".material-info")).to_contain_text("scene_observations_v1")
        self.page.locator("#f-request").fill(request)
        if not self.page.locator("#f-width").is_visible():
            self.page.locator("#launch-options summary").click()
        for field, value in (("width", width), ("height", height), ("time", time)):
            self.page.locator("#f-" + field).fill(str(value))
        return self.submit("规划包绑定")

    def register_plan(self) -> None:
        self.page.locator(".register summary").click()
        self.page.locator('[data-register] [name="pack"]').set_input_files(self.plan)
        self.page.locator("[data-register] button").click()

    def test_planning_package_must_match_each_fixed_input(self) -> None:
        for field, values in [
            ("规划要求", {"request": "只复现阴影"}),
            ("宽度", {"width": 39}),
            ("高度", {"height": 29}),
            ("时刻", {"time": 0}),
        ]:
            with self.subTest(field=field):
                self.create_planning(**values)
                self.register_plan()
                expect(self.page.locator(".registration-note")).to_contain_text(field)
                expect(self.page.locator("[data-into=generation]")).to_have_count(0)

    def test_rejects_invalid_observations_before_planning(self) -> None:
        self.new_task("planning")
        for file, incorrect in [
            ("elements.json", {}),
            ("features.json", [{"id": "F1", "description": "存在但没有主归属"}]),
            ("relations.json", [{"id": "R1", "description": "未知引用", "participants": ["E2", "F999"]}]),
        ]:
            with self.subTest(file=file):
                path = self.observation / file
                original = path.read_bytes()
                path.write_text(json.dumps(incorrect), encoding="utf-8")
                with self.assertRaises(ValueError):
                    read_observation_package(self.observation)
                self.page.locator('[data-upload="observation"]').set_input_files(self.observation)
                expect(self.page.locator(".material .form-error")).to_be_visible()
                expect(self.page.locator("#asset-observation")).to_have_value("")
                path.write_bytes(original)
        self.page.locator('[data-upload="observation"]').set_input_files(self.observation)
        expect(self.page.locator(".material-info")).to_contain_text("scene_observations_v1")

    def test_both_historical_selectors_bind_same_producer_and_version(self) -> None:
        sources = []
        for selector in ("from-run", "asset-observation"):
            self.new_task("planning")
            self.page.locator("#from-run").select_option("")
            self.page.locator("#" + selector).select_option("run-nfpsol7c/observation")
            self.page.locator("#f-request").fill(REQUEST)
            self.submit("核对来源")
            self.page.locator('.io [data-file="configuration"]').click()
            config = json.loads(self.page.locator("#dialog-body pre").inner_text())
            sources.append(config["upstream"])
            self.assertEqual(config["arguments"]["observation"]["producer"], "run-tdxkifde")
            self.page.locator("#close-viewer").click()
            self.page.locator("[data-source-record]").click()
            expect(self.page.locator("#run-picker")).to_have_value("run-tdxkifde")
        self.assertEqual(sources[0], sources[1])

    def test_cross_tab_options_refresh_without_replacing_form(self) -> None:
        run = self.create_planning()
        peer: Page = self.context.new_page()
        peer.goto(WORKBENCH.as_uri() + "?page=new&target=generation")
        peer.locator("#from-run").select_option("run-nfpsol7c/planning")
        peer.locator("#f-sketch").select_option("S1")
        peer.locator("#f-name").fill("正在填写")
        peer.locator("#f-name").evaluate("el => el.setSelectionRange(1,3)")
        self.register_plan()
        expect(peer.locator(f'#from-run option[value="{run}/out1"]')).to_have_count(1)
        expect(peer.locator("#from-run")).to_have_value("run-nfpsol7c/planning")
        expect(peer.locator("#f-sketch")).to_have_value("S1")
        expect(peer.locator("#f-name")).to_have_value("正在填写")
        self.assertEqual(peer.locator("#f-name").evaluate("el => [el.selectionStart,el.selectionEnd]"), [1, 3])
        peer.locator("#from-run").select_option(run + "/out1")
        expect(peer.locator(".flow-file")).to_contain_text("规划包")

    def test_old_registered_package_is_rechecked_after_reload(self) -> None:
        run = self.create_planning()
        self.register_plan()
        expect(self.page.locator("[data-into=generation]")).to_be_visible()
        expect(self.page.locator("#storage-status")).to_contain_text("已保存")
        for mismatch in (False, True):
            # 模拟修复前保存的行, 验证有效旧版本仍可使用, 条件不符的旧版本保留只读记录.
            self.page.evaluate(
                """({run,mismatch})=>new Promise((resolve,reject)=>{
                    const open=indexedDB.open("shader-deep-workbench-v1:"+location.pathname);
                    open.onerror=()=>reject(open.error);
                    open.onsuccess=()=>{
                        const db=open.result,tx=db.transaction("runs","readwrite"),store=tx.objectStore("runs");
                        const req=store.get(run);
                        req.onsuccess=()=>{
                            const row=req.result;
                            delete row.registeredOutputs[0].handoffChecked;
                            if(mismatch)row.documents.configuration.body.arguments.time=2.5;
                            store.put(row);
                        };
                        tx.onabort=()=>reject(tx.error);tx.oncomplete=()=>{db.close();resolve();};
                    };
                })""",
                {"run": run, "mismatch": mismatch},
            )
            self.page.reload()
            expect(self.page.locator("#run-picker")).to_have_value(run)
            expect(self.page.locator("[data-into=generation]")).to_have_count(0 if mismatch else 1)
        expect(self.page.locator(".flow-panel")).to_contain_text("旧产物")
        self.new_task("generation")
        expect(self.page.locator(f'#from-run option[value="{run}/out1"]')).to_have_count(0)

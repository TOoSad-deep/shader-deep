"""工作台继续探索控件的浏览器行为检查, 不访问模型服务."""

from pathlib import Path
from unittest import TestCase

from playwright.sync_api import expect, sync_playwright

_SCRIPT = Path(__file__).resolve().parents[2] / "src" / "shader_deep" / "web" / "assets" / "studio-exploration.js"


class ExplorationBrowserTests(TestCase):
    def test_launch_is_explicit_and_confirmation_checks_the_delivered_candidate(self) -> None:
        with sync_playwright() as playwright, playwright.chromium.launch() as browser:
            page = browser.new_page()
            page.route("http://localhost/exploration", lambda route: route.fulfill(body='<main id="host"></main>', content_type="text/html"))
            page.goto("http://localhost/exploration")
            page.add_script_tag(path=_SCRIPT)
            page.evaluate(
                """() => {
                    window.job = {id: 'original', status: 'completed', details: {sketch_id: 'S1'},
                        workflow: {exploration_available: true, sketches: [{id: 'S1', name: '固定方案', alternatives: [{reason: '使用软边遮罩'}]}]}};
                    window.posts = [];
                    window.panel = window.SDEXPLORATION.mount({
                        host: document.querySelector('#host'), getJob: () => window.job, isBusy: () => false,
                        refresh: async () => {}, select: id => { window.selected = id; },
                        post: async (url, payload) => { window.posts.push({url, payload}); return {id: 'child'}; }
                    });
                    window.panel.render();
                }"""
            )
            page.get_by_text("从已交付版本继续探索", exact=True).click()
            relationship = page.get_by_role("combobox", name="画法关系", exact=True)
            expect(relationship).to_have_value("")
            page.get_by_label("想尝试什么").fill("复用原画法检查亮度")
            page.get_by_role("button", name="开始探索").click()
            self.assertEqual(page.evaluate("window.posts"), [])
            relationship.select_option("different_implementation")
            page.get_by_role("button", name="开始探索").click()
            self.assertEqual(page.evaluate("window.posts"), [])
            page.get_by_label("本轮规划路线").select_option(label="S1 备选 1 · 使用软边遮罩")
            strict = page.get_by_role("checkbox", name="严格采用", exact=False)
            autonomous = page.get_by_role("checkbox", name="自主推进", exact=False)
            expect(strict).not_to_be_checked()
            expect(autonomous).not_to_be_checked()
            strict.check()
            expect(autonomous).not_to_be_checked()
            autonomous.check()
            page.get_by_role("button", name="开始探索").click()
            self.assertEqual(page.evaluate("window.posts[0].url"), "/api/explore/original")
            self.assertEqual(page.evaluate("window.posts[0].payload.relationship"), "different_implementation")
            self.assertEqual(page.evaluate("window.posts[0].payload.selection"), {"sketch_id": "S1", "alternative_index": 0})
            self.assertTrue(page.evaluate("window.posts[0].payload.strict_adoption"))
            self.assertTrue(page.evaluate("window.posts[0].payload.autonomous"))
            self.assertEqual(page.evaluate("window.selected"), "child")

            page.evaluate(
                """() => {
                    window.job = {id: 'child', source: 'original', status: 'completed', workflow: {exploration: {
                        delivered_candidate_id: 'v1', group: {relationship: 'unconfirmed'},
                        source: {candidate_id: 'accepted', frame: {width: 32, height: 24, time: 1.5}},
                        request: {intention: '复用原画法检查亮度'}
                    }}};
                    window.panel.render();
                }"""
            )
            expect(page.get_by_text("原交付候选 accepted", exact=False)).to_be_visible()
            page.get_by_role("combobox", name="实际画法关系").select_option("same_implementation")
            page.get_by_label("确认理由").fill("代码改写后仍是同一种构造方式")
            page.evaluate("window.job.workflow.exploration.delivered_candidate_id = 'v2'")
            page.get_by_role("button", name="确认画法关系").click()
            expect(page.get_by_role("status")).to_contain_text("已变化")
            self.assertEqual(page.evaluate("window.posts.length"), 1)
            page.evaluate("window.panel.render()")
            page.get_by_role("combobox", name="实际画法关系").select_option("same_implementation")
            page.get_by_label("确认理由").fill("核对当前候选")
            page.get_by_role("button", name="确认画法关系").click()
            self.assertEqual(page.evaluate("window.posts[1].url"), "/api/explore/child/classify")
            self.assertEqual(page.evaluate("window.posts[1].payload.expected_candidate_id"), "v2")

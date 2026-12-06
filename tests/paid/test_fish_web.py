import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "song-cover-paid" / "scripts"))
import fish_web as web


class WebTaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "input.mp3"
        self.source.write_bytes(b"ID3" + bytes(128))
        self.path = self.root / ".fish-web-split.json"
        self.identity, self.output_name = web.upload_identity("split", self.source, "")

    def test_only_accept_bound_fish_task_url(self):
        url = "https://fish.audio/app/stem-splitter/?taskId=" + "a"*32
        self.assertEqual(web.task_link("split",url+"&unused=private"), url)
        for bad in [url.replace("fish.audio/", "fish.audio.test/"), url.replace("https:", "http:"),
                    url+"&taskId="+"b"*32, url.replace("app/stem-splitter", "app/voice-changer")]:
            self.assertIsNone(web.task_link("split", bad))

    def test_uncertain_never_charges_again(self):
        web.persist(self.path, {"identity":self.identity,"attempted":True})
        for attempt in range(2):
            r = web.run_web("split", self.root, self.source, None, self.root/"profile", allow_charge=True)
            self.assertEqual(r["state"], "uncertain")
            self.assertFalse((self.root/"profile").exists())

    def test_transient_browser_failure_preserves_charge_fence(self):
        bound = {"attempted":True, "task_url":"https://fish.audio/app/stem-splitter/?taskId="+"b"*32}
        transport = type("Error", (Exception,), {"__module__":"playwright._impl._errors"})
        for error in [TimeoutError(), transport("Page.goto: net::ERR_CONNECTION_RESET"),
                      transport("Page.goto: Page crashed")]:
            self.assertEqual(web.browser_failure(error,{})["state"], "retryable")
            self.assertEqual(web.browser_failure(error,{"attempted":True})["state"], "uncertain")
            reread = web.browser_failure(error,bound)
            self.assertEqual((reread["state"], reread["task_url"]), ("retryable", bound["task_url"]))
        self.assertEqual(web.browser_failure(ValueError("invalid voice"),{})["state"], "waiting_input")

    def test_delayed_download_retries_only_for_existing_task(self):
        page = MagicMock()
        page.locator.return_value.get_by_role.return_value.count.return_value = 0
        bound = {"task_url":"https://fish.audio/app/stem-splitter/?taskId="+"b"*32}
        for checkpoint, state in [({}, "waiting_input"), (bound, "retryable")]:
            self.assertEqual(web.retrieve(page,"split",self.root,checkpoint,self.path,self.output_name)["state"],state)

    def test_native_lock_requires_a_live_headed_browser_on_this_profile(self):
        pid = "381"
        p = self.root / "profile"
        proc = self.root / "proc"
        (proc/pid).mkdir(parents=True)
        args = proc / pid / "cmdline"
        self.assertFalse(web.interactive_browser_args(p,proc))
        with patch.object(os,"readlink",return_value=socket.gethostname()+"-"+pid):
            cmd = b"/opt/chrome/chrome\0" + os.fsencode("--user-data-dir="+str(p)) + b"\0"
            for argv, expected in [(cmd,True),(cmd+b"--headless=new\0",False),
                                   (cmd.replace(b"user-data-dir=",b"other="),False)]:
                args.write_bytes(argv)
                self.assertEqual(bool(web.interactive_browser_args(p,proc)),expected)
            args.unlink()
            self.assertFalse(web.interactive_browser_args(p,proc))

    def test_busy_profile_retries_same_bound_task_when_window_closes(self):
        profile=self.root/"profile"
        cp={"identity":self.identity,"attempted":True,
            "task_url":"https://fish.audio/app/stem-splitter/?taskId="+"b"*32}
        web.persist(self.path,cp)
        sdk=MagicMock()
        chromium=sdk.sync_playwright.return_value.__enter__.return_value.chromium
        with patch.dict(sys.modules,{"playwright.sync_api":sdk}), patch.object(web,"web_page") as visit:
            with patch.object(web,"interactive_browser_args",return_value=[b"chrome"]):
                self.assertEqual(web.run_web("split",self.root,self.source,None,profile)["state"],"retryable")
                chromium.launch_persistent_context.assert_not_called()
            chromium.launch_persistent_context.side_effect=RuntimeError("browser singleton acquired")
            with patch.object(web,"interactive_browser_args",side_effect=[(), [b"chrome"]]):
                held=web.run_web("split",self.root,self.source,None,profile)
                self.assertEqual(held["state"],"retryable")
                self.assertEqual(held["task_url"],cp["task_url"])
                visit.assert_not_called()
            chromium.launch_persistent_context.side_effect=None
            visit.return_value={"state":"ready"}
            with patch.object(web,"interactive_browser_args",return_value=()):
                self.assertEqual(web.run_web("split",self.root,self.source,None,profile)["state"],"ready")
                self.assertEqual(visit.call_args.args[5],cp)
                self.assertEqual(json.loads(self.path.read_text()),cp)

    def test_local_cdp_only_for_dedicated_profile(self):
        p = self.root/"DevToolsActivePort"
        uuid = "12345678-1234-1234-1234-123456789abc"
        args=[b"--remote-debugging-address=127.0.0.1",b"--remote-debugging-port=0"]
        p.write_text("35567\n/devtools/browser/"+uuid)
        self.assertEqual(web.dedicated_cdp(self.root,args),"ws://127.0.0.1:35567/devtools/browser/"+uuid)
        self.assertIsNone(web.dedicated_cdp(self.root,[b"--remote-debugging-address=0.0.0.0",args[1]]))
        p.write_text("35567\nwss://other.example/path")
        self.assertIsNone(web.dedicated_cdp(self.root,args))

    def test_recover_only_modal_for_same_uploaded_file(self):
        pages = [MagicMock(url="https://fish.audio/app/voice-changer/") for _ in range(2)]
        browser = MagicMock(contexts=[MagicMock(pages=pages)])
        for page, matches in zip(pages, (1, 0)):
            page.get_by_role.return_value.is_visible.return_value = True
            panel, header = MagicMock(), MagicMock()
            page.locator.side_effect = {"[role=\"tabpanel\"]": panel, "header": header}.__getitem__
            panel.get_by_text.return_value.count.return_value = matches
            header.all_inner_texts.return_value = ["Voice Changer", "My Team Plus"]
        self.assertIs(web.attached_page(browser, "cover-current.mp3"), pages[0])
        pages[0].locator("header").all_inner_texts.return_value = ["Login / Sign up"]
        self.assertIsNone(web.attached_page(browser, "cover-current.mp3"))

    def test_recovery_reloads_only_a_proven_crashed_fish_tool_in_place(self):
        browser = MagicMock(contexts=[Mock(pages=[])])
        cdp = browser.new_browser_cdp_session.return_value
        listener = {}
        cdp.on.side_effect = lambda event, callback: listener.update(callback=callback)
        targets = [
            {"targetId": name, "type": "page", "url": url} for name, url in [
                ("blank", "about:blank"), ("other", "https://other.invalid/app/voice-changer/"),
                ("login", "https://fish.audio/login/"), ("healthy", "https://fish.audio/app/voice-changer/"),
                ("crashed", "https://fish.audio/app/stem-splitter/")]]
        inspected, reloaded = [], []

        def send(method, params=None):
            if method == "Target.getTargets":
                return {"targetInfos": targets}
            if method == "Target.attachToTarget":
                inspected.append(params["targetId"])
                return {"sessionId": params["targetId"]}
            if method == "Target.sendMessageToTarget":
                sid, command = params["sessionId"], json.loads(params["message"])
                if command["method"] == "Inspector.enable":
                    if sid == "crashed":
                        listener["callback"]({"sessionId": sid, "message": '{"method":"Inspector.targetCrashed"}'})
                    listener["callback"]({"sessionId": sid, "message": '{"id":1,"result":{}}'})
                elif command["method"] == "Page.reload":
                    reloaded.append(sid)
            return {}

        cdp.send.side_effect = send
        self.assertTrue(web.reload_crashed_fish_tab(browser))
        self.assertEqual(inspected, ["healthy", "crashed"])
        self.assertEqual(reloaded, ["crashed"])
        cdp.detach.assert_called_once()

    def test_signed_in_interactive_tab_reused_and_guest_can_login_without_closing(self):
        profile=self.root/"profile"
        profile.mkdir()
        (profile/"DevToolsActivePort").write_text("38619\n/devtools/browser/12345678-1234-1234-1234-123456789abc")
        sdk=MagicMock()
        chromium=sdk.sync_playwright.return_value.__enter__.return_value.chromium
        browser=chromium.connect_over_cdp.return_value
        page=Mock(url="https://fish.audio/app/voice-changer/")
        other=Mock(url="https://unrelated.invalid/")
        browser.contexts=[Mock(pages=[page,other])]
        header=page.get_by_role.return_value
        picker=Mock()
        picker.is_visible.return_value=False
        page.get_by_role.side_effect=lambda role,**_:picker if role=="dialog" else header
        header.is_visible.return_value=True
        guest=header.get_by_role.return_value
        guest.is_visible.return_value=True
        args=[b"--remote-debugging-address=127.0.0.1", b"--remote-debugging-port=0"]
        with patch.dict(sys.modules,{"playwright.sync_api":sdk}), patch.object(web,"interactive_browser_args",return_value=args), patch.object(web,"web_page") as visit:
            self.assertEqual(web.run_web("split",self.root,self.source,None,profile)["state"],"waiting_login")
            visit.assert_not_called()
            browser.contexts[0].pages = []
            for restored in (True, False):
                with patch.object(web, "reload_crashed_fish_tab", return_value=restored):
                    out = web.run_web("split",self.root,self.source,None,profile)
                    self.assertEqual(out["state"], "retryable")
                    visit.assert_not_called()
            browser.contexts[0].pages = [page, other]
            guest.is_visible.return_value=False
            header.inner_text.return_value="Stem Splitter 123.4k Upgrade My Team Plus"
            visit.return_value={"state":"ready"}
            self.assertEqual(web.run_web("split",self.root,self.source,None,profile)["state"],"ready")
            self.assertIs(visit.call_args.args[0],page)
            other.get_by_role.assert_not_called()
            chromium.launch_persistent_context.assert_not_called()
            browser.close.assert_not_called()

    def test_received_outputs_reuse_hashes_before_opening_browser(self):
        import hashlib
        outputs={}
        for part in web.OUTPUTS["split"]:
            data=b"ID3"+part.encode()*40
            outputs[part]=hashlib.sha256(data).hexdigest()
            (self.root/("fish-"+part+".mp3")).write_bytes(data)
        web.persist(self.path, {"identity":self.identity,"attempted":True, "outputs":outputs})
        r=web.run_web("split", self.root, self.source, None, self.root/"profile", allow_charge=False)
        self.assertEqual(set(r["files"]), set(web.OUTPUTS["split"]))
        self.assertFalse((self.root/"profile").exists())
        (self.root/"fish-vocals.mp3").write_bytes(b"ID3"+bytes(209))
        self.assertEqual(web.run_web("split",self.root,self.source,None,self.root/"profile")["state"],"uncertain")

    def test_actual_submit_precedes_click_with_durable_fence(self):
        fake = Mock(url="https://fish.audio/app/stem-splitter/")
        fake.get_by_role.return_value.get_by_role.return_value.is_visible.return_value=False
        button=Mock()
        def click(**_):
            self.assertTrue(json.loads(self.path.read_text())["attempted"])
            self.assertEqual(json.loads(self.path.read_text())["charge_job_id"], "c"*24)
            raise ConnectionError("lost browser")
        button.click.side_effect=click
        cp={"identity":self.identity}
        with patch.object(web,"configure",return_value=(button,(1500,3000))):
            with self.assertRaises(ConnectionError):
                web.web_page(fake,"split",self.source,"",self.root,cp,self.path,self.output_name,True,"c"*24)
        r=web.run_web("split", self.root, self.source, None, self.root/"profile", allow_charge=True)
        self.assertEqual(r["state"],"uncertain")

    def test_actual_credits_must_belong_to_this_finished_task(self):
        tid="b"*32
        cp={"task_url":"https://fish.audio/app/voice-changer/?taskId="+tid}
        r=Mock(url="https://api.fish.audio/task/"+tid,status=200,request=Mock(method="GET"))
        entry={"_id":tid,"type":"voice-changer","state":"finished","finished_at":"2026-12-02",
               "parameters":{"file_name":self.output_name,"estimated_credit_count":400},"credit_count":375}
        r.json.return_value=entry
        self.assertEqual(web.task_receipt(r,"convert",cp,self.output_name),{"phase":"finished","credits":375})
        canonical="https://platform.r2.fish.audio/voice_changer_output/"+tid+"/output.mp3"
        for target, accepted in [(canonical,True),(canonical.replace("platform.r2.fish.audio","not-fish.example"),False),
                                 (canonical.replace(tid,"a"*32),False),(canonical+"?redirect=foo",False)]:
            r.json.return_value=dict(entry,result=target)
            self.assertEqual(web.task_receipt(r,"convert",cp,self.output_name).get("converted_url"),canonical if accepted else None)
        for alt in [{"state":"pending"},{"_id":"a"*32},{"parameters":{"file_name":"other.mp3"}},{"type":"audio-separation"}]:
            r.json.return_value=dict(entry,**alt)
            self.assertIsNone(web.task_receipt(r,"convert",cp,self.output_name))
        for invalid in (True,None,-1):
            r.json.return_value=dict(entry,credit_count=invalid)
            self.assertEqual(web.task_receipt(r,"convert",cp,self.output_name),{"phase":"finished"})
        r.json.return_value=dict(entry,state="working",finished_at=None)
        self.assertEqual(web.task_receipt(r,"convert",cp,self.output_name),{"phase":"running"})
        r.json.return_value=dict(entry,state="processing")
        del r.json.return_value["finished_at"]  # Fish omits this field during real processing.
        self.assertEqual(web.task_receipt(r,"convert",cp,self.output_name),{"phase":"running"})
        r.json.return_value=dict(entry,state="failed",generate_error="processing error")
        self.assertEqual(web.task_receipt(r,"convert",cp,self.output_name),{"phase":"failed"})
        r.json.return_value=entry
        r.url="https://fish.audio.example/task/"+tid
        self.assertIsNone(web.task_receipt(r,"convert",cp,self.output_name))

    def test_task_receipt_sets_its_own_long_running_or_failed_status(self):
        page=Mock()
        receive=[]
        page.on.side_effect=lambda event,fn: receive.append(fn)
        cp={"task_url":"https://fish.audio/app/stem-splitter/?taskId="+"a"*32}
        def missing_controls(*args):
            receive[-1](Mock())
            return {"state":"waiting_input"}
        for expected in ("running","failed"):
            with patch.object(web,"task_receipt",return_value={"phase":expected}), patch.object(web,"process_page",side_effect=missing_controls):
                out=web.web_page(page,"split",self.source,"",self.root,cp,self.path,self.output_name,False)
                self.assertEqual(out["state"],expected)

    def test_task_bound_converted_output_bypasses_shared_browser_downloads(self):
        page=MagicMock()
        url="https://platform.r2.fish.audio/voice_changer_output/"+("d"*32)+"/output.mp3"
        cp={}
        def save(source,target):
            self.assertEqual(source,url)
            target.write_bytes(b"ID3"+bytes(128))
            return True
        with patch.object(web,"download_task_media",side_effect=save):
            out=web.retrieve(page,"convert",self.root,cp,self.path,"cover-ours.mp3",{"converted_url":url})
        self.assertEqual(out["state"],"ready")
        self.assertIn("converted",cp["outputs"])
        self.assertTrue(web.mp3_head(Path(out["files"]["converted"])))
        page.expect_download.assert_not_called()

    def test_no_charge_without_permission_or_balance(self):
        fake = Mock(url="https://fish.audio/app/stem-splitter/")
        fake.get_by_role.return_value.get_by_role.return_value.is_visible.return_value=False
        for permit,quote in [(False,(1500,3000)),(True,(1500,500)),(True,None)]:
            b=Mock(); cp={"identity":self.identity}
            with patch.object(web,"configure",return_value=(b,quote)):
                out=web.web_page(fake,"split",self.source,"",self.root,cp,self.path,self.output_name,permit)
                self.assertEqual(out["state"],"waiting_input")
                b.click.assert_not_called()
                self.assertFalse(self.path.exists())

    def test_member_voice_picker_scopes_selection_to_the_requested_voice_card(self):
        for layout, search_visible in (("button", False), ("button", True), ("tab", False)):
            with self.subTest(layout=layout, search_visible=search_visible):
                page=MagicMock()
                panel=MagicMock()
                dialog=MagicMock()
                page.get_by_role.side_effect=lambda role,**_:dialog if role=="dialog" else panel
                search,old_explore,tab,use=MagicMock(),MagicMock(),MagicMock(),MagicMock()
                def picker(role,*,name,exact=False):
                    if role in ("textbox", "searchbox"):
                        self.assertRegex("Search Voice" if layout=="tab" else "Search", name)
                        return box
                    return {"tab":tab,"button":old_explore}[role]
                box=MagicMock()
                box.or_.return_value=search
                tab.is_visible.return_value=layout=="tab"
                dialog.get_by_role.side_effect=picker
                search.is_visible.return_value=search_visible
                avatar=dialog.locator.return_value
                avatar.count.return_value=1
                avatar.locator.return_value.get_by_role.return_value=use
                use.count.return_value=1
                panel.inner_text.return_value="400 / 1,000 credits"
                button,cost=web.configure(page,"convert",self.source,"cover-example.mp3",("a" * 32))
                self.assertEqual(cost,(400,1000))
                if layout=="tab":
                    tab.click.assert_called_once_with()
                    old_explore.click.assert_not_called()
                elif search_visible:
                    old_explore.click.assert_not_called()
                else:
                    old_explore.click.assert_called_once_with()
                search.fill.assert_called_once_with(("a" * 32))
                use.press.assert_called_once_with("Enter")
                button.click.assert_not_called()
                avatar.count.return_value=2
                with self.assertRaisesRegex(ValueError,"不唯一"):
                    web.configure(page,"convert",self.source,"cover-example.mp3",("a" * 32))
                use.press.assert_called_once_with("Enter")

    def test_downloads_exact_task_filenames_and_checks_the_received_file(self):
        for stage in ("split", "convert"):
            with self.subTest(stage=stage):
                root=self.root/stage
                root.mkdir()
                page=MagicMock()
                main=page.locator.return_value
                names=[web.PREFIXES[k]+"cover-abc.mp3" for k in web.OUTPUTS[stage]]
                buttons={name:MagicMock() for name in names}
                for name,button in buttons.items():
                    button.count.return_value=1
                    button.is_enabled.return_value=True
                    def clicked(*,timeout,filename=name):
                        downloaded=page.expect_download.return_value.__enter__.return_value.value
                        downloaded.suggested_filename=filename.upper()
                        downloaded.failure.return_value=None
                        downloaded.save_as.side_effect=lambda file:file.write_bytes(b"ID3"+bytes(128))
                    button.click.side_effect=clicked
                if stage=="split":
                    def match_button(role, *, name):
                        self.assertEqual(role,"button")
                        self.assertFalse(name.search("Download Isolated-cover-unrelated.mp3"))
                        exact=[b for f,b in buttons.items() if name.search("Download "+f)]
                        self.assertEqual(len(exact),1)
                        return exact[0]
                    main.get_by_role.side_effect=match_button
                else:
                    label=main.get_by_text.return_value
                    row=label.locator.return_value
                    row.get_by_role.return_value=buttons[names[0]]
                cp={"task_url":"https://fish.audio/example"}
                r=web.retrieve(page,stage,root,cp,root/"checkpoint.json","cover-abc.wav")
                self.assertEqual(set(r["files"]),set(web.OUTPUTS[stage]))
                if stage=="convert":
                    pattern=main.get_by_text.call_args.args[0]
                    self.assertTrue(pattern.fullmatch(names[0]))
                    self.assertFalse(pattern.search("converted-cover-other.mp3"))
                    row.get_by_role.assert_called_once_with("button",name="Download",exact=True)
                    main.get_by_role.assert_not_called()


if __name__ == "__main__":
    unittest.main()

import base64, importlib, json, os, secrets, unittest

ROW = {"account_id": 7, "level": "ERROR", "event_type": "x", "message": "token: abc полный текст", "error": "boom", "metadata": {"a": [1, 2], "session": "keep"}}


def fresh(env):
    for k in ("PH_LOG_KEYS", "PH_LOG_ACTIVE", "SUPABASE_SERVICE_ROLE_KEY"):
        os.environ.pop(k, None)
    os.environ.update(env)
    import log_privacy
    log_privacy.keys.cache_clear()
    return importlib.reload(log_privacy)


class T(unittest.TestCase):
    def test_roundtrip_keeps_everything(self):
        lp = fresh({"SUPABASE_SERVICE_ROLE_KEY": "svc-key"})
        s = lp.seal(ROW)
        self.assertEqual(s["message"], lp.MARK); self.assertIsNone(s["error"])
        self.assertNotIn("полный", json.dumps(s, ensure_ascii=False)); self.assertNotIn("boom", json.dumps(s))
        self.assertEqual(s["account_id"], 7)
        d = lp.display(s)
        self.assertEqual((d["message"], d["error"], d["metadata"]), (ROW["message"], ROW["error"], ROW["metadata"]))   # без маскирования

    def test_plain_rows_untouched(self):
        lp = fresh({"SUPABASE_SERVICE_ROLE_KEY": "k"})
        self.assertEqual(lp.display(ROW), ROW)

    def test_no_keys_plain_and_starts(self):
        lp = fresh({})
        self.assertEqual(lp.seal(ROW), ROW)

    def test_explicit_keys_and_old_derived_still_readable(self):
        lp = fresh({"SUPABASE_SERVICE_ROLE_KEY": "svc"})
        old = lp.seal(ROW)
        key = base64.b64encode(secrets.token_bytes(32)).decode()
        lp = fresh({"SUPABASE_SERVICE_ROLE_KEY": "svc", "PH_LOG_KEYS": json.dumps({"v1": key})})
        new = lp.seal(ROW)
        self.assertEqual(new["metadata"]["kid"], "v1")
        self.assertEqual(lp.display(old)["message"], ROW["message"]); self.assertEqual(lp.display(new)["message"], ROW["message"])

    def test_bad_explicit_keys_fall_back(self):
        lp = fresh({"SUPABASE_SERVICE_ROLE_KEY": "svc", "PH_LOG_KEYS": "{oops"})
        self.assertEqual(lp.display(lp.seal(ROW))["message"], ROW["message"])

    def test_wrong_key_and_tamper(self):
        lp = fresh({"SUPABASE_SERVICE_ROLE_KEY": "a"}); s = lp.seal(ROW)
        lp = fresh({"SUPABASE_SERVICE_ROLE_KEY": "b"}); self.assertIn("зашифрована", lp.display(s)["message"])
        lp = fresh({"SUPABASE_SERVICE_ROLE_KEY": "a"})
        t = dict(s, level="INFO"); self.assertIn("зашифрована", lp.display(t)["message"])

    def test_https_only(self):
        lp = fresh({})
        self.assertEqual(lp.https_base("https://x.supabase.co/"), "https://x.supabase.co")
        for bad in ("http://x.supabase.co", "https://u:p@x.co", "https://x.co?a=1"):
            with self.assertRaises(ValueError): lp.https_base(bad)

    def test_compresses(self):
        lp = fresh({"SUPABASE_SERVICE_ROLE_KEY": "a"})
        big = dict(ROW, message="повтор " * 500)
        self.assertLess(len(json.dumps(lp.seal(big))), len(json.dumps(big)))


if __name__ == "__main__":
    unittest.main()

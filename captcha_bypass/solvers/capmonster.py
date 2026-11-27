"""CapMonster Cloud (https://capmonster.cloud) — ML solver.

CapMonster deliberately mirrors the Anti-Captcha task API (same createTask /
getTaskResult shape and the same *Proxyless task-type names), so this is a
near-twin of :mod:`anti_captcha` with a different host + key name. Docs:
https://docs.capmonster.cloud
"""
import requests
from .base import BaseSolver, SolveError

API = "https://api.capmonster.cloud"

TASK_TYPE = {
    "recaptcha_v2": "ReCaptchaV2TaskProxyless",
    "recaptcha_v3": "ReCaptchaV3TaskProxyless",
    "turnstile": "TurnstileTaskProxyless",
    "hcaptcha": "HCaptchaTaskProxyless",
}


class CapMonsterSolver(BaseSolver):
    name = "capmonster"
    supports = ("recaptcha_v2", "recaptcha_v3", "turnstile", "hcaptcha")
    price = {"recaptcha_v2": 0.60, "recaptcha_v3": 0.90, "turnstile": 1.20, "hcaptcha": 1.20}

    def solve(self, kind, sitekey, url, action=None, min_score=None):
        task = {"type": TASK_TYPE[kind], "websiteURL": url, "websiteKey": sitekey}
        if kind == "recaptcha_v3":
            task["pageAction"] = action or "verify"
            task["minScore"] = min_score if min_score is not None else 0.3

        r = requests.post(
            f"{API}/createTask",
            json={"clientKey": self.key, "task": task},
            timeout=30,
        ).json()
        if r.get("errorId"):
            raise SolveError(f"capmonster submit: {r.get('errorCode')} {r.get('errorDescription')}")
        task_id = r["taskId"]

        def check():
            res = requests.post(
                f"{API}/getTaskResult",
                json={"clientKey": self.key, "taskId": task_id},
                timeout=30,
            ).json()
            if res.get("errorId"):
                raise SolveError(f"capmonster poll: {res.get('errorCode')}")
            if res.get("status") == "ready":
                sol = res["solution"]
                return sol.get("gRecaptchaResponse") or sol.get("token")
            return "processing"

        return self._poll(check)

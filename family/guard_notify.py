"""Text-only SMS notifications through Twilio."""
import json
import re

import aiohttp


async def send_sms(config, message):
    url = "https://api.twilio.com/2010-04-01/Accounts/" + config["sms_account"] + "/Messages.json"
    auth = aiohttp.BasicAuth(config["sms_account"], config["sms_token"])
    async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=8)) as client:
        async with client.post(url, auth=auth, allow_redirects=False,
                               data={"From": config["sms_from"], "To": config["sms_to"], "Body": message}) as response:
            if response.status != 201:
                return False
            result = json.loads(await response.content.read(32769))
            return bool(result.get("sid")) and result.get("status") not in ("failed", "undelivered", "canceled")


def checked_channels(config):
    e164 = r"\+[1-9]\d{6,14}"
    if config["sms_enabled"] and not (re.fullmatch(r"AC[0-9A-Fa-f]{32}", config["sms_account"]) and
            config["sms_token"] and all(re.fullmatch(e164, config[key]) for key in ("sms_from", "sms_to"))):
        raise ValueError("请检查 Twilio Account SID、Auth Token 和带区号的号码")

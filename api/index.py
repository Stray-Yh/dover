import json
import os
import re
import traceback
import urllib.error
import urllib.request

from flask import Flask, request, jsonify
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

app = Flask(__name__)

# DISCORD SETTINGS
APPLICATION_ID = "1575698303562293258"
GUILD_ID = "1569834289997021318"
CLAIM_CHANNEL_ID = "1575697457264857228"

# PLAYFAB SETTINGS
PLAYFAB_TITLE_ID = "13CBFD"
REWARD_ITEM_ID = "LMADW."

# PUBLIC GAME CONFIG (safe to send to the game)
PHOTON_APP_ID_REALTIME = "3028a7ad-f0ad-4fad-a71d-c86dc5aa87d1"
PHOTON_APP_ID_VOICE = "5ecbdd7b-3257-4f9a-ada9-dd68d9ab5c8f"


def env(name, default=None):
    value = os.environ.get(name, default)
    if not value or not str(value).strip():
        raise RuntimeError(f"Missing environment variable: {name}")
    return str(value).strip()


def json_bytes(value):
    return json.dumps(value).encode("utf-8")


def api_request(method, url, payload=None, headers=None, timeout=15):
    data = None if payload is None else json_bytes(payload)
    request_headers = {
        "Content-Type": "application/json",
        "User-Agent": "StumpTagRebornClaimBot/1.0",
    }
    if headers:
        request_headers.update(headers)

    req = urllib.request.Request(url, data=data, method=method, headers=request_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {detail[:1000]}")


# UPSTASH REDIS
def redis_command(*args):
    url = env("UPSTASH_REDIS_REST_URL").rstrip("/")
    token = env("UPSTASH_REDIS_REST_TOKEN")
    req = urllib.request.Request(
        url,
        data=json_bytes(list(args)),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Redis HTTP {exc.code}: {detail[:500]}")

    if "error" in result:
        raise RuntimeError(f"Redis error: {result['error']}")
    return result.get("result")


def claim_key(playfab_id):
    return "stump_tag_claim:" + playfab_id


def reserve_claim(playfab_id):
    return redis_command("SET", claim_key(playfab_id), "processing", "NX") == "OK"


def finish_claim(playfab_id):
    redis_command("SET", claim_key(playfab_id), "claimed")


def get_claim_status(playfab_id):
    return redis_command("GET", claim_key(playfab_id))


# DISCORD API
def discord_api(method, path, payload=None, timeout=10):
    token = env("DISCORD_BOT_TOKEN")
    return api_request(
        method,
        "https://discord.com/api/v10" + path,
        payload,
        headers={"Authorization": f"Bot {token}"},
        timeout=timeout,
    )


def register_discord_command():
    command = {
        "name": "claimdiscord",
        "description": "Claim your Stump Tag Reborn reward",
        "type": 1,
    }
    return discord_api(
        "POST",
        f"/applications/{APPLICATION_ID}/guilds/{GUILD_ID}/commands",
        command,
    )


def verify_discord_request(headers, body):
    signature = headers.get("X-Signature-Ed25519")
    timestamp = headers.get("X-Signature-Timestamp")
    if not signature or not timestamp:
        return False
    try:
        public_key = env("DISCORD_PUBLIC_KEY")
        VerifyKey(bytes.fromhex(public_key)).verify(
            timestamp.encode("utf-8") + body,
            bytes.fromhex(signature),
        )
        return True
    except (ValueError, BadSignatureError, RuntimeError):
        return False


def message_response(content):
    # type 4 = reply right away, flags 64 = only the user sees it
    return jsonify({"type": 4, "data": {"content": content, "flags": 64}})


def get_text_input_value(components, wanted_id):
    for component in components or []:
        if component.get("type") == 1:
            found = get_text_input_value(component.get("components", []), wanted_id)
            if found is not None:
                return found
        if component.get("custom_id") == wanted_id:
            return component.get("value")
    return None


def grant_playfab_item(playfab_id):
    title_id = env("PLAYFAB_TITLE_ID", PLAYFAB_TITLE_ID)
    secret_key = env("PLAYFAB_SECRET_KEY")
    item_id = env("REWARD_ITEM_ID", REWARD_ITEM_ID)

    url = f"https://{title_id}.playfabapi.com/Server/GrantItemsToUsers"
    payload = {
        "ItemGrants": [
            {
                "PlayFabId": playfab_id,
                "ItemId": item_id,
                "Annotation": "Stump Tag Reborn Discord claim",
            }
        ]
    }

    result = api_request(
        "POST", url, payload, headers={"X-SecretKey": secret_key}, timeout=8
    )

    results = result.get("data", {}).get("ItemGrantResults", [])
    if not results:
        raise RuntimeError("PlayFab returned no item grant results.")
    if results[0].get("Result") is not True:
        raise RuntimeError(
            f"PlayFab did not grant item {item_id}. Result: {results[0].get('Result')}"
        )
    return result


def process_claim(interaction, player_id):
    """Runs the whole claim and returns the text to show the user."""
    data = interaction.get("data", {})
    custom_id = data.get("custom_id", "")
    original_channel = custom_id.split(":", 1)[1] if ":" in custom_id else ""

    if original_channel != CLAIM_CHANNEL_ID:
        return "This claim can only be completed in the designated claim channel."

    if not player_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", player_id):
        return "That Player ID doesn't look valid. Try again."

    if not reserve_claim(player_id):
        if get_claim_status(player_id) == "claimed":
            return (
                "You've already claimed your Discord reward! "
                "Each Player ID can only claim once."
            )
        return (
            "A claim for this Player ID is already processing "
            "or needs moderator review."
        )

    try:
        print("CLAIM STARTED:", player_id)
        grant_playfab_item(player_id)
        print("PLAYFAB REWARD GRANTED:", player_id)
        finish_claim(player_id)
        print("CLAIM SAVED:", player_id)
    except Exception as exc:
        # Keep the reservation so an uncertain PlayFab result is never granted twice.
        print("CLAIM ERROR:", repr(exc))
        print(traceback.format_exc())
        return f"Claim failed: {str(exc)[:250]}. Contact a moderator."

    return "Reward granted! Please restart your game."


def game_config():
    return jsonify(
        {
            "version": "v2",
            "playfabTitleId": 13CBFD,
            "photonAppIdRealtime": 3028a7ad-f0ad-4fad-a71d-c86dc5aa87d1,
            "photonAppIdVoice": 5ecbdd7b-3257-4f9a-ada9-dd68d9ab5c8f,
        }
    )


def register_route():
    try:
        supplied = request.headers.get("Authorization", "")
        if supplied != "Bearer " + env("SETUP_SECRET"):
            return jsonify({"error": "Unauthorized"}), 401
        result = register_discord_command()
        return jsonify({"success": True, "command": result})
    except Exception as exc:
        print("REGISTRATION ERROR:", repr(exc))
        print(traceback.format_exc())
        return jsonify({"error": str(exc)}), 500


def discord_route():
    body = request.get_data()

    if not verify_discord_request(request.headers, body):
        return jsonify({"error": "Invalid Discord request signature"}), 401

    try:
        interaction = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return jsonify({"error": "Invalid JSON"}), 400

    interaction_type = interaction.get("type")

    # Discord endpoint verification
    if interaction_type == 1:
        return jsonify({"type": 1})

    data = interaction.get("data", {})

    # Slash command -> open the modal
    if interaction_type == 2 and data.get("name") == "claimdiscord":
        if str(interaction.get("channel_id", "")) != CLAIM_CHANNEL_ID:
            return message_response(
                "You can only use `/claimdiscord` in the designated claim channel."
            )
        return jsonify(
            {
                "type": 9,
                "data": {
                    "custom_id": f"claimdiscord:{CLAIM_CHANNEL_ID}",
                    "title": "Claim your Discord reward",
                    "components": [
                        {
                            "type": 1,
                            "components": [
                                {
                                    "type": 4,
                                    "custom_id": "player_id",
                                    "label": "Stump Tag Reborn Player ID",
                                    "style": 1,
                                    "min_length": 1,
                                    "max_length": 64,
                                    "placeholder": "Enter your Player ID",
                                    "required": True,
                                }
                            ],
                        }
                    ],
                },
            }
        )

    # Modal submitted -> do the claim and reply (must finish within 3 seconds)
    if interaction_type == 5 and str(data.get("custom_id", "")).startswith("claimdiscord:"):
        player_id = get_text_input_value(data.get("components", []), "player_id")
        text = process_claim(interaction, (player_id or "").strip())
        return message_response(text)

    return message_response("I don't recognize that command.")


@app.route("/", defaults={"path": ""}, methods=["GET", "POST"])
@app.route("/<path:path>", methods=["GET", "POST"])
def entry(path):
    if request.method == "GET":
        if request.args.get("config") == "1":
            return game_config()
        return jsonify({"ok": True, "service": "Stump Tag Reborn claim bot"})

    if request.args.get("register") == "1":
        return register_route()

    return discord_route()

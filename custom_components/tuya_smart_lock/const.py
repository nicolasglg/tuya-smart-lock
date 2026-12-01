"""Constants for Tuya Smart Lock."""

DOMAIN = "tuya_smart_lock"

CONF_ACCESS_ID = "access_id"
CONF_ACCESS_SECRET = "access_secret"
CONF_DEVICE_ID = "device_id"
CONF_DEVICE_NAME = "device_name"
CONF_API_REGION = "api_region"

# Tuya Cloud data centers: https://developer.tuya.com/en/docs/iot/api-request?id=Ka4a8uuo1j4t4
API_REGIONS = {
    "eu": "openapi.tuyaeu.com",
    "eu_west": "openapi-weaz.tuyaeu.com",
    "us": "openapi.tuyaus.com",
    "us_east": "openapi-ueaz.tuyaus.com",
    "cn": "openapi.tuyacn.com",
    "in": "openapi.tuyain.com",
    "sg": "openapi-sg.iotbing.com",
}

# Tuya Message Service (Pulsar) hosts, one per data center, for real-time device reports.
PUSH_HOSTS = {
    "eu": "mqe.tuyaeu.com",
    "eu_west": "mqe-weaz.tuyaeu.com",
    "us": "mqe.tuyaus.com",
    "us_east": "mqe-ueaz.tuyaus.com",
    "cn": "mqe.tuyacn.com",
    "in": "mqe.tuyain.com",
    "sg": "mqe-sg.iotbing.com",
}

# Datapoints a lock reports when it has just been opened, one per unlock method
# (Tuya standard lock instruction set); the value identifies the user or method.
# Settings such as unlock_switch or visitor requests (unlock_request) are not listed.
UNLOCK_RECORD_CODES = frozenset({
    "unlock_fingerprint",
    "unlock_password",
    "unlock_temporary",
    "unlock_dynamic",
    "unlock_offline_pd",
    "unlock_card",
    "unlock_face",
    "unlock_key",
    "unlock_eye",
    "unlock_hand",
    "unlock_finger_vein",
    "unlock_double",
    "unlock_app",
    "unlock_ble",
    "unlock_phone_remote",
    "unlock_voice_remote",
    "open_inside",
})

# Tuya device categories that are locks / access control
LOCK_CATEGORIES = {
    "mk",        # Access control
    "ms",        # Smart lock
    "jtmsbh",    # Smart lock (legacy)
    "jtmspro",   # Smart lock pro
    "gyms",      # Gym locker
    "hotelms",   # Hotel lock
    "videolock", # Video lock
    "photolock", # Photo lock
}

TICKET_ENDPOINT = "/v1.0/devices/{device_id}/door-lock/password-ticket"
DOOR_OPERATE_ENDPOINT = "/v1.0/smart-lock/devices/{device_id}/password-free/door-operate"
PASSWORD_FREE_OPEN_DOOR_ENDPOINT = "/v1.0/devices/{device_id}/door-lock/password-free/open-door"
STATUS_ENDPOINT = "/v1.0/iot-03/devices/{device_id}/status"
SHADOW_PROPERTIES_ENDPOINT = "/v2.0/cloud/thing/{device_id}/shadow/properties"
DEVICES_ENDPOINT = "/v1.0/users/{uid}/devices"
REMOTE_UNLOCKS_ENDPOINT = "/v1.0/devices/{device_id}/door-lock/remote-unlocks"

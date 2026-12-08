MIN_BLENDER = (5, 3, 0)


NINESYNC_NAME = "NineSync"


NINESYNC_CATEGORY = "NineSync"


NINESYNC_MAIN_LABEL = NINESYNC_NAME + ": PMM Bridge"


LOG_TEXT_NAME = "NineSyncLog"


LOG_TEXT_MAX_LINES = 3000


ACTION_PREFIX = "MMDBridge_"


CAMERA_COLLECTION = "MMD_Camera"
CAMERA_FOCUS_TRACK = "MMDBridge_Camera_Focus"
CAMERA_APERTURE_TRACK = "MMDBridge_Camera_Aperture"
TWIST_AIM = "NineSync Twist Aim"
STUDIO_CAMERA_COLLECTION = "MMDX12 Cameras"
STUDIO_CAMERA_PART = "studio_camera"
STUDIO_CAMERA_UID = "ninesync_studio_camera_uid"


LIGHT_COLLECTION = "MMD_Sun"


FOLLOW_PREFIX = "MMDBridgeFollow"


UNIT_SCALE = 1.0


TEMP_PREFIX = "mmd_bridge_"


TEMP_DIR_NAME = "mmd_bridge"


STALE_TEMP_SECONDS = 300


FRAME_EPSILON = 1e-4


CLIP_TRACK_NAME = "MMDBridge"


UV_KEY_PREFIX = "MMDUV_"


UV_NODE_PREFIX = "MMDBridgeUV"


UV_ATTRIBUTE_PREFIX = "MMDBridgeUV_"


UV_SLIDER_LIMIT = 10.0


PMM_FPS = 30.0


# Version of what a sync writes into Blender, hashed into every sync record in place of
# the add-on version. Bump it only when an import of unchanged PMM data and settings
# would write different actions, so updates that change nothing else re-import nothing.
IMPORT_FORMAT = 2


AUDIO_STATE_SIZE = 28


AUDIO_PATH_LENGTH = 256


AUDIO_STRIP_NAME = "MMDBridge_Audio"


AUDIO_EXTENSIONS = (".wav", ".mp3", ".ogg", ".flac", ".aac", ".m4a")


REPORT_TEXT_NAME = "NineSyncReport"


REPORT_LOG_LINES = 300


ADDON_PACKAGE = __name__.rsplit(".", 2)[0]


MMD_TOOLS_URL = "https://extensions.blender.org/add-ons/mmd-tools/"


FX_URL = ""


WRAP_MARGIN = 40


WRAP_CHAR = 6.2


PMM_TEMPLATE_PATH = "assets/kagamine.pmm"


PMX_EXTENSIONS = (".pmx", ".pmd")


# MMD draws an .x file ten times larger than its coordinates (FX undoes the same factor
# on import), so mesh coordinates are written divided by it.
ACCESSORY_UNIT = 10.0


# Folder beside the PMM that receives the .x files written for exported props.
PROP_FOLDER = "accessories"


MODEL_FOLDER = "models"

from contextvars import ContextVar
from threading import Lock

LOG_PATH = ""

RUN_LOCK = Lock()
ACTIVE_USAGE_TRACKER = None
LAST_USAGE_SUMMARY = None
LAST_PAPER_PDF = None
PAPER_FALLBACK_AVAILABLE = True
PRINT_USAGE_SUMMARY = ContextVar("print_usage_summary", default=True)
INTERACTIVE_CACHE = ContextVar("interactive_cache", default=True)

START_FLAG = False
FIRST_MAIN = False


EXIT_FLAG = False
INIT_FLAG = False
# WORKFLOW_FLAG = False
# AGENTCREATE_FLAS = False

# AGENT_CREATOR_AGENT_STATE = False
# META_AGENT_LAST_QUERY = ''
# WORKFLOW_CREATOR_AGENT_STATE = False
# WORKFLOW_AGENT_LAST_QUERY = ''

# container_name = 'auto_agent'
# port = 12345
# test_pull_name = 'autoagent_mirror'
# git_clone = True
# local_env = False

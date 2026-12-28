import os
from dotenv import load_dotenv
import global_state
from research_agent.harness import resolve_harness_name
from research_agent.inno.environment.local_sandbox import resolve_execution_mode
from research_agent.inno.tcp_server import DEFAULT_TIMEOUT, command_timeout
from research_agent.llm_config import (
    DEFAULT_COMPLETION_MODEL,
    DEFAULT_EMBEDDING_MODEL,
    resolve_cheep_model,
    resolve_provider_config,
)

from research_agent.token_budget import BudgetConfig

load_dotenv()  # 加载.env文件
# utils: 
def str_to_bool(value):
    """convert string to bool"""
    true_values = {'true', 'yes', '1', 'on', 't', 'y'}
    false_values = {'false', 'no', '0', 'off', 'f', 'n'}
    
    if isinstance(value, bool):
        return value
        
    if not value:
        return False
        
    value = str(value).lower().strip()
    if value in true_values:
        return True
    if value in false_values:
        return False
    return True  # default return True


DOCKER_WORKPLACE_NAME = os.getenv('DOCKER_WORKPLACE_NAME', 'workplace_meta')
GITHUB_AI_TOKEN = os.getenv('GITHUB_AI_TOKEN', None)
SEARCH_PROVIDER = os.getenv("SEARCH_PROVIDER", "auto")
AGENT_HARNESS = resolve_harness_name()
AI_USER = os.getenv('AI_USER', "ai-sin")
LOCAL_ROOT = os.getenv('LOCAL_ROOT', os.getcwd())

DEBUG = str_to_bool(os.getenv('DEBUG', True))

DEFAULT_LOG = str_to_bool(os.getenv('DEFAULT_LOG', True))
LOG_PATH = os.getenv('LOG_PATH', None)
LOG_PATH = global_state.LOG_PATH
EVAL_MODE = str_to_bool(os.getenv('EVAL_MODE', False))
BASE_IMAGES = os.getenv('BASE_IMAGES', "tjbtech1/airesearcher:v1")
# The bundled image targets amd64. An empty PLATFORM lets Docker choose.
PLATFORM = os.getenv("PLATFORM", "linux/amd64")
EXECUTION_MODE = resolve_execution_mode()
LOCAL_PYTHON = os.getenv("LOCAL_PYTHON", "")
COMMAND_TIMEOUT = command_timeout(os.getenv("COMMAND_TIMEOUT", str(DEFAULT_TIMEOUT)))

_budget_config = BudgetConfig.from_env()
MAX_TOKENS_BUDGET = _budget_config.max_tokens
MAX_COST_USD = _budget_config.max_cost_usd
BUDGET_WARN_RATIO = _budget_config.warn_ratio
TOKEN_USAGE_LOG = _budget_config.log_each_call
TOKEN_USAGE_REPORT_PATH = _budget_config.report_path

COMPLETION_MODEL = os.getenv('COMPLETION_MODEL') or DEFAULT_COMPLETION_MODEL
EMBEDDING_MODEL = os.getenv('EMBEDDING_MODEL') or DEFAULT_EMBEDDING_MODEL
CHEEP_MODEL = resolve_cheep_model()
_llm_config = resolve_provider_config(COMPLETION_MODEL)
LLM_PROVIDER = _llm_config.provider
LLM_API_KEY = _llm_config.api_key
API_BASE_URL = _llm_config.api_base

# GPUS = os.getenv('GPUS', "all")
GPUS = os.getenv('GPUS', None)

FN_CALL = str_to_bool(os.getenv('FN_CALL', True))
ADD_USER = str_to_bool(os.getenv('ADD_USER', False))

NON_FN_CALL = str_to_bool(os.getenv('NON_FN_CALL', False))

NOT_SUPPORT_SENDER = ["mistral", "groq"]


MUST_ADD_USER = ["deepseek/deepseek-reasoner", "o1-mini"]
NOT_SUPPORT_FN_CALL = ["o1-mini", "deepseek/deepseek-reasoner"]
NOT_USE_FN_CALL = [ "deepseek/deepseek-chat"] + NOT_SUPPORT_FN_CALL

if EVAL_MODE:
    DEFAULT_LOG = False

# if "deepseek" in COMPLETION_MODEL:
#     os.environ["http_proxy"] = "http://127.0.0.1:7890"
#     os.environ["https_proxy"] = "http://127.0.0.1:7890"



import base64
import logging
import os
import queue
import re
import shutil
import tempfile
import threading
from datetime import datetime
from html import escape
from inspect import signature
from pathlib import Path
from urllib.parse import quote

try:
    import gradio as gr
except ModuleNotFoundError as error:
    if error.name != "gradio":
        raise
    if __name__ == "__main__":
        raise SystemExit(
            'Install the Web GUI dependencies with pip install -e ".[webui]" and try again.'
        ) from None
    raise

import pandas as pd
from dotenv import dotenv_values, set_key, unset_key

import global_state
from main_ai_researcher import (
    DETAILED_IDEA_MODE,
    ENV_FILE,
    PAPER_MODE,
    PROJECT_DIR,
    REFERENCE_IDEA_MODE,
    get_paper_selection,
    main_ai_researcher,
    normalize_mode,
)
from research_agent.token_budget import BudgetExceededError, format_usage_status

logger = logging.getLogger(__name__)
LOG_DIR = PROJECT_DIR / "logs" / "webui"
LOGO = PROJECT_DIR / "assets" / "logo.png"
LOG_FILE = None
PAPER_LOG = None
RUN_BUTTON_LOCK = threading.Lock()
ENV_LOCK = threading.RLock()
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
LOG_TITLE = re.compile(r"\*{2,} (.+?) \*{2,}")
HARNESS_LOG = re.compile(r"^\[([a-z0-9_-]+)\] (.+)$")
TOOL_RESULTS = {
    "execute_command",
    "run_python",
    "create_file",
    "write_file",
    "list_files",
    "gen_code_tree_structure",
}
ENV_HEADERS = ["Variable Name", "Value", "Retrieval Guide"]
MASKED = "[saved credential]"
try:
    DEFAULT_ENV_TEMPLATE = (PROJECT_DIR / ".env.template").read_text(encoding="utf-8")
except FileNotFoundError:
    DEFAULT_ENV_TEMPLATE = "# Configure AI-Researcher using the Settings tab.\n"
# Start with the documented examples commented out so users can choose a provider.
DEFAULT_ENV_TEMPLATE = "".join(
    f"# {line}" if ENV_NAME.match(line) and "=" in line else line
    for line in DEFAULT_ENV_TEMPLATE.splitlines(keepends=True)
)
MODULE_DESCRIPTIONS = {
    DETAILED_IDEA_MODE: "Enter a research idea and optionally add reference papers. The agent plans, implements and tests the idea.",
    REFERENCE_IDEA_MODE: "Enter reference papers. The agent proposes an idea and implements it. The prompt is unused in this mode.",
    PAPER_MODE: "Draft and compile a paper from completed research for the CATEGORY and INSTANCE_ID in your settings.",
}
ENV_GUIDES = {
    "LLM_PROVIDER": "Provider preset for the research models, such as openai, anthropic, or openai_compatible.",
    "API_BASE_URL": "Custom API base URL. Include /v1 for an OpenAI-compatible server.",
    "LLM_API_KEY": "Optional override for the research provider's API key.",
    "SEARCH_PROVIDER": "auto, academic, a single provider, or a comma-separated fallback list.",
    "TAVILY_API_KEY": "https://app.tavily.com/",
    "SERPER_API_KEY": "https://serper.dev/api-key",
    "EXECUTION_MODE": "docker, local, or auto. Local runs research code directly on the host.",
    "LOCAL_ROOT": "Optional root directory for local and external-harness workspaces.",
    "RUN_GENERATE_PAPER": "Set to true to draft and compile a LaTeX PDF automatically after an external harness run.",
    "PAPER_WORKSPACE": "Optional research workspace path for external harness paper generation.",
    "PAPER_OUTPUT_DIR": "Optional output directory for generated LaTeX sources and PDF.",
    "PAPER_MAX_REPAIR_ATTEMPTS": "Maximum LaTeX compilation self-repair attempts (0-5, default: 2).",
    "MAX_TOKENS_BUDGET": "Maximum cumulative chat tokens per run. Empty or 0 disables the limit.",
    "MAX_COST_USD": "Maximum estimated chat cost in USD per run. Empty or 0 disables the limit.",
    "OPENAI_API_KEY": "https://platform.openai.com/api-keys",
    "OPENROUTER_API_KEY": "https://openrouter.ai/keys",
    "TRUSTEDROUTER_API_KEY": "https://trustedrouter.com/console/api-keys?utm_source=ai-researcher",
    "ANTHROPIC_API_KEY": "https://console.anthropic.com/settings/keys",
    "GEMINI_API_KEY": "https://aistudio.google.com/app/apikey",
    "DEEPSEEK_API_KEY": "https://platform.deepseek.com/api_keys",
    "QWEN_API_KEY": "https://help.aliyun.com/zh/model-studio/developer-reference/get-api-key",
    "CHUNKR_API_KEY": "https://chunkr.ai/",
    "FIRECRAWL_API_KEY": "https://www.firecrawl.dev/",
}
EXAMPLES = [
    [
        "1. The proposed model designed in this paper is designed to improve the performance of Vector Quantized Variational AutoEncoders (VQ-VAEs) by addressing issues with gradient propagation through the non-differentiable vector quantization layer.\n\n2. The core methodologies utilized include:\n   - **Rotation and Rescaling Transformation**: A linear transformation that alters the encoder output to align it with the nearest codebook vector without changing the forward pass output.\n   - **Gradient Propagation Method**: The proposed model ensures that gradients flow from the decoder to the encoder while preserving the angle between the gradient and codebook vector.\n   - **Codebook Management**: Utilizes the connection between the encoder output and the corresponding codebook vectors to mitigate codebook collapse and improve utilization.\n\n3. The primary functions of these components are:\n   - The rotation and rescaling transformation modifies how the encoder output is quantized and how information is retained during backpropagation, enabling gradients to reflect the true positioning of the encoder output relative to the codebook vectors.\n   - The gradient propagation method redefines how gradients are transported back to the encoder, allowing for an enhanced and nuanced movement through the quantization layer, which leads to a better performance during training.\n   - Codebook management practices help in maintaining a diverse set of codebook vectors throughout training, avoiding scenarios where multiple vectors become redundant or unused.\n\n4. Implementation details for each component:\n   - **Key Parameters**: \n     - Codebook size should be configured based on the complexity of the dataset (e.g., 1024 or 8192).\n     - Commitment loss coefficient (\u03b2) is typically set within [0.25, 2].\n   - **Input/Output Specifications**: \n     - Input to the encoder is a continuous high-dimensional vector, while the output is a corresponding quantized vector from the codebook.\n     - The output for reconstruction is generated using the decoder applied to the transformed codebook vectors.\n   - **Important Constraints**: \n     - Ensure that the codebook is updated correctly with an exponential moving average procedure, and treat both rotation and rescaling during the forward pass as constants with respect to the gradient.\n\n5. Step-by-Step Integration of Components:\n   - **Step 1**: Input the data vector into the encoder to obtain the continuous representation.\n   - **Step 2**: Identify the nearest codebook vector to the encoder output.\n   - **Step 3**: Compute the rotation matrix that aligns the encoder output to the codebook vector.\n   - **Step 4**: Apply the rotation and rescaling transformation to obtain the modified output for the decoder (i.e., `\u02dc q`).\n   - **Step 5**: Feed `\u02dc q` into the decoder to produce the reconstructed output.\n   - **Step 6**: Compute the loss using the reconstruction and apply backpropagation.\n   - **Step 7**: During backpropagation, modify the gradient transfer process to maintain the angle using the proposed model, replacing traditional shortcuts in gradient computation.\n\n6. Critical implementation details affecting performance:\n   - The choice of rotation matrix calculation should ensure computational efficiency\u2014using Householder transformations to minimize resource demands.\n   - The deployment of the stop-gradient technique effectively turns off the back-propagation through the quantization layer, which is essential to reflect the intended change without inducing undesired noise in the gradient updates.\n   - Monitor the codebook usage regularly during training to detect any potential collapse early and adjust the training dynamics (e.g., learning rate) accordingly to maintain effective utilization throughout the training period.",
        "1. Title: Neural discrete representation learning; The proposed model proposed in this paper restructures the gradient propagation through the vector quantization layer of VQ-VAEs, directly building upon the foundational methods established in this study.\n\n2. Title: Straightening out the straight-through estimator: Overcoming optimization challenges in vector quantized networks; The proposed model is proposed as an improvement over the STE, aiming to preserve more gradient information and enhance codebook utilization, thereby overcoming the optimization challenges highlighted in this paper.\n\n3. Title: Estimating or propagating gradients through stochastic neurons for conditional computation; The STE method introduced in this paper serves as the baseline approach that the proposed model aims to improve upon, offering a more nuanced gradient propagation mechanism.\n\n4. Title: High-resolution image synthesis with latent diffusion models; The proposed model is evaluated on VQGANs as utilized in latent diffusion models presented in this study, showcasing significant improvements in reconstruction metrics and codebook utilization.\n\n5. Title: Finite scalar quantization: Vq-vae made simple; By introducing the proposed approach, this study provides an alternative to the methods discussed in this paper, further enhancing training stability and performance in VQ-VAEs.\n\n6. Title: Elements of information theory; The current paper references information theory concepts from this study to explain the importance of low quantization error and high codebook utilization in vector quantization.\n\n7. Title: Vector-quantized image modeling with improved vqgan; The proposed approach is applied to VQGANs as discussed in this study, resulting in improved reconstruction metrics and more efficient codebook usage.\n\n8. Title: Uvim: A unified modeling approach for vision with learned guiding codes; The proposed approach builds upon the vector quantization methodologies discussed in this study, aiming to enhance codebook utilization and gradient efficiency.\n\n9. Title: Auto-encoding variational bayes; The loss function for VQ-VAEs used in the proposed approach follows the ELBO conventions set forth in this study.\n\n10. Title: Categorical reparameterization with gumbel-softmax; The Gumbel-Softmax trick is discussed as one of the methods to sidestep the STE in vector quantization, providing context for the advantages offered by the proposed model.",
        DETAILED_IDEA_MODE,
    ],
    [
        "",
        "Title: Graph Neural Networks: A Review of Methods and Applications; You can use this paper in the following way: Core methodologies of GNNs were integrated into the proposed model framework to enhance understanding of graph data.\nTitle: Deep Graph Infomax; You can use this paper in the following way: The DGI approach was used to enhance self-supervision in the instruction tuning of the proposed model.\nTitle: Semi-Supervised Classification with Graph Convolutional Networks; You can use this paper in the following way: The concepts from GCNs were adapted for improving generalization in zero-shot learning scenarios.\nTitle: Attention is All You Need; You can use this paper in the following way: Self-attention principles were utilized in the proposed model to effectively manage graph structural information.\nTitle: Graph Attention Networks; You can use this paper in the following way: Attention mechanisms from GATs were integrated to enhance the proposed model's performance on graph tasks.\nTitle: BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding; You can use this paper in the following way: BERT's architecture was adapted for encoding text in relation to graph data.\nTitle: Learning Transferable Visual Models From Natural Language Supervision; You can use this paper in the following way: The design of self-supervised instruction tuning in the proposed model was influenced by the methodologies proposed in this paper.\nTitle: Gpt-gnn: Generative pre-training of graph neural networks; You can use this paper in the following way: The generative pre-training concepts informed the development of the proposed model's learning strategies.",
        REFERENCE_IDEA_MODE,
    ],
    [
        "",
        "Title: Denoising diffusion probabilistic models; You can use this paper in the following way: Used as a foundational reference for the denoising processes and model architecture.\nTitle: Generative adversarial nets; You can use this paper in the following way: Referenced for underlying generative capabilities which influenced our proposed model design.\nTitle: Image-noise Optimal Transport in Generative Models; You can use this paper in the following way: Served as a framework for understanding and applying transport concepts to the proposed model.\nTitle: Improving consistency models with generator-induced coupling; You can use this paper in the following way: Detailed analysis of generator behaviors informed our component enhancements.\nTitle: Conditional wasser- stein distances with applications in bayesian ot flow matching; You can use this paper in the following way: Informed the adjustments made in our distance evaluation framework.\nTitle: Imagenet: A large-scale hierarchical image database; You can use this paper in the following way: Utilized CIFAR-10 as a benchmark derived from this foundational work.",
        REFERENCE_IDEA_MODE,
    ],
]


def get_base64_image(image_path):
    return "data:image/png;base64," + base64.b64encode(
        Path(image_path).read_bytes()
    ).decode("ascii")


def init_env_file():
    with ENV_LOCK:
        try:
            fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return ENV_FILE
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(DEFAULT_ENV_TEMPLATE)
    return ENV_FILE


def load_env_vars():
    """Read effective run settings without modifying the process environment."""
    values = {
        key: (value, ".env file")
        for key, value in dotenv_values(init_env_file()).items()
        if value is not None
    }
    values.update({key: (value, "System") for key, value in os.environ.items()})
    return values


def get_env_var_value(key):
    return load_env_vars().get(key, ("", ""))[0]


def is_credential(key):
    key = key.upper()
    return re.search(
        r"(?:^|_)(?:KEY|SECRET|PASSWORD|TOKEN|CREDENTIALS?)(?:_|$)", key
    ) is not None and key not in {
        "TOKEN_USAGE_LOG",
        "TOKEN_USAGE_REPORT_PATH",
    }


def is_api_related(key):
    return (
        key.upper() in ENV_GUIDES
        or is_credential(key)
        or key.upper()
        in {
            "COMPLETION_MODEL",
            "CHEEP_MODEL",
            "EMBEDDING_MODEL",
            "AGENT_HARNESS",
            "HARNESS_MODEL",
            "HARNESS_TIMEOUT",
            "HARNESS_MAX_TURNS",
            "HARNESS_STAGES",
            "HARNESS_ATTACH_MCP",
            "HARNESS_MCP_ALLOW_EXEC",
            "HARNESS_SKILLS_DIR",
            "CHECKPOINT_DIR",
            "CHECKPOINT_RUN_ID",
            "RESUME_RUN",
            "PAPER_WORKSPACE",
            "PAPER_OUTPUT_DIR",
            "PAPER_RUN_ID",
            "PAPER_MAX_REPAIR_ATTEMPTS",
            "RUN_GENERATE_PAPER",
            "LOCAL_PYTHON",
            "CATEGORY",
            "INSTANCE_ID",
            "TASK_LEVEL",
            "CONTAINER_NAME",
            "WORKPLACE_NAME",
            "CACHE_PATH",
            "PORT",
            "MAX_ITER_TIMES",
            "TOKEN_USAGE_LOG",
            "TOKEN_USAGE_REPORT_PATH",
            "BUDGET_WARN_RATIO",
        }
    )


def get_api_guide(key):
    return ENV_GUIDES.get(key.upper(), "")


def _file_settings():
    return {
        key: value
        for key, value in dotenv_values(init_env_file(), interpolate=False).items()
        if value is not None
    }


def update_env_table():
    rows = []
    for key, value in sorted(_file_settings().items()):
        guide = get_api_guide(key)
        if guide.startswith("https://"):
            guide = f'<a href="{escape(guide)}" target="_blank" rel="noopener noreferrer">Get API key</a>'
        rows.append([key, MASKED if value and is_credential(key) else value, guide])
    return rows


def _write_env_changes(updates, removals=()):
    path = init_env_file()
    # Apply the whole edit before replacing the live file. The new file has private permissions.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp_path = Path(stream.name)
    try:
        shutil.copyfile(path, temp_path)
        for key, value in updates.items():
            set_key(temp_path, key, value)
        for key in removals:
            unset_key(temp_path, key)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def _validate_env_name(key):
    if not ENV_NAME.fullmatch(key):
        raise ValueError(
            "Variable names must contain only letters, digits and underscores, and start with a letter or underscore."
        )


def add_env_var(key, value):
    key = key.strip()
    try:
        _validate_env_name(key)
        with ENV_LOCK:
            _write_env_changes({key: value})
    except (ValueError, OSError) as error:
        return False, str(error) if isinstance(
            error, ValueError
        ) else "Could not write .env."
    return True, f"Saved {key} to .env."


def delete_env_var(key):
    key = key.strip()
    try:
        _validate_env_name(key)
        with ENV_LOCK:
            if key in _file_settings():
                _write_env_changes({}, [key])
    except (ValueError, OSError) as error:
        return False, str(error) if isinstance(
            error, ValueError
        ) else "Could not write .env."
    return True, f"Removed {key} from .env."


def save_env_table_changes(data, original=None):
    """Save a pandas table. Only remove names present when the table was loaded."""
    if not isinstance(data, pd.DataFrame) or list(data.columns) != ENV_HEADERS:
        return "❌ Save failed. Refresh the settings table and try again."
    try:
        with ENV_LOCK:
            current = _file_settings()
            updates = {}
            for key, value, _ in data.itertuples(index=False, name=None):
                name = "" if pd.isna(key) else str(key).strip()
                if not name:
                    continue
                _validate_env_name(name)
                if name in updates:
                    raise ValueError(f"{name} appears more than once.")
                value = "" if pd.isna(value) else str(value)
                if value == MASKED and is_credential(name):
                    if name not in current:
                        raise ValueError(f"Enter a new value for {name}.")
                    value = current[name]
                updates[name] = value
            shown = current.keys() if original is None else set(original)
            removals = (shown & current.keys()) - updates.keys()
            changes = {
                key: value
                for key, value in updates.items()
                if current.get(key) != value
            }
            if changes or removals:
                _write_env_changes(changes, removals)
    except ValueError as error:
        return f"❌ Save failed. {escape(str(error))}"
    except OSError:
        return "❌ Save failed. Could not write .env."
    return "✅ Settings saved to .env."


def refresh_env_table():
    rows = update_env_table()
    return rows, [row[0] for row in rows]


def save_and_refresh_env_table(data, original):
    status = save_env_table_changes(data, original)
    if status.startswith("❌"):
        return status, gr.skip(), gr.skip()
    return status, *refresh_env_table()


def _existing_file(path, message):
    if path is None or not Path(path).is_file():
        raise gr.Error(message)
    return str(Path(path).resolve())


def return_log_file():
    return _existing_file(
        LOG_FILE, "No research log is available. Run a research mode first."
    )


def return_paper_log_file():
    return _existing_file(
        PAPER_LOG, "No paper log is available. Run Paper Generation Agent first."
    )


def return_paper_file():
    try:
        args = get_paper_selection(
            {key: value for key, (value, _) in load_env_vars().items()}
        )
    except ValueError as error:
        raise gr.Error(str(error)) from None
    relative = (
        Path(args.research_field)
        / "target_sections"
        / args.instance_id.lower()
        / "iclr2025_conference.pdf"
    )
    for base in (PROJECT_DIR, PROJECT_DIR / "paper_agent"):
        path = base / relative
        if path.is_file() and path.resolve().is_relative_to(
            base / relative.parts[0] / "target_sections"
        ):
            return str(path.resolve())
    raise gr.Error(
        "Paper PDF not found. Generate a paper for the selected category and instance first."
    )


def _log_message(title, lines):
    timestamp, *body = lines or [""]
    text = "\n".join(body).strip()
    if not text:
        return None
    if title == "Receive Task":
        _, _, task = text.partition("\n")
        return {"role": "user", "content": f"**Task {timestamp}**\n\n{task or text}"}
    if title == "Assistant Message":
        sender, _, content = text.partition(":")
        return {
            "role": "assistant",
            "content": f"**{sender} {timestamp}**\n\n{content.strip()}",
        }
    if (
        title == "Tool Execution"
        and body[0].partition(":")[2].strip() not in TOOL_RESULTS
    ):
        return None
    if title in {"Tool Calls", "Tool Execution"}:
        return {
            "role": "assistant",
            "content": f"**{title}**\n\n````text\n{text}\n````",
        }
    return None


def parse_logs_incrementally(lines, messages, *, final=False):
    """Return complete log entries and the number of lines that can be consumed."""
    messages = list(messages)
    section_start = None
    title = None
    consumed = 0
    for index, line in enumerate(lines):
        stripped = line.rstrip()
        if match := LOG_TITLE.fullmatch(stripped):
            if (
                title
                and section_start is not None
                and (message := _log_message(title, lines[section_start + 1 : index]))
            ):
                messages.append(message)
            section_start, title = index, match[1]
            consumed = index
        elif title is None:
            if match := HARNESS_LOG.fullmatch(stripped):
                messages.append(
                    {"role": "assistant", "content": f"**[{match[1]}]** {match[2]}"}
                )
            consumed = index + 1
    if final:
        if (
            title
            and section_start is not None
            and (message := _log_message(title, lines[section_start + 1 :]))
        ):
            messages.append(message)
        return messages, len(lines)
    return messages, section_start if title is not None else consumed


def get_latest_logs(state, offset, *, path, mode, final=False):
    if path is None:
        return state, offset
    try:
        with Path(path).open("rb") as stream:
            stream.seek(offset)
            raw = stream.readlines()
    except OSError:
        logger.warning("Could not read the current run log")
        return state, offset

    if raw and not final and not raw[-1].endswith(b"\n"):
        raw.pop()
    lines = [line.decode("utf-8", errors="replace").rstrip("\r\n") for line in raw]
    if mode == PAPER_MODE:
        messages, count = list(state), len(lines)
        if lines:
            messages.append({"role": "assistant", "content": "\n\n".join(lines)})
    else:
        messages, count = parse_logs_incrementally(lines, state, final=final)
    return messages, offset + sum(map(len, raw[:count]))


def update_module_description(module_name):
    mode = normalize_mode(module_name)
    return (
        MODULE_DESCRIPTIONS.get(mode, "No description available")
        if isinstance(mode, str)
        else "No description available"
    )


def validate_input(question, reference, mode):
    if not isinstance(mode, str) or mode not in MODULE_DESCRIPTIONS:
        return "Unsupported module"
    if mode == DETAILED_IDEA_MODE and not (question or "").strip():
        return "A research idea is required"
    if mode == REFERENCE_IDEA_MODE and not (reference or "").strip():
        return "Reference papers are required"
    return None


def _safe_error(error):
    message = str(error)
    try:
        settings = load_env_vars()
    except OSError:
        return "The run failed and its settings could not be read."
    secrets = {
        value for key, (value, _) in settings.items() if value and is_credential(key)
    }
    for value in sorted(secrets, key=len, reverse=True):
        message = message.replace(value, "[redacted]").replace(
            quote(value, safe=""), "[redacted]"
        )
    return message


def run_ai_researcher(question, reference, module_name, *, log_path=None):
    mode = normalize_mode(module_name)
    if error := validate_input(question, reference, mode):
        return error, "", f"❌ Error: {error}"
    try:
        answer = main_ai_researcher(
            question, (reference or "").strip() or None, mode, log_path=log_path
        )
    except BudgetExceededError as error:
        message = _safe_error(error)
        return message, format_usage_status(error.snapshot), f"❌ Error: {message}"
    except Exception as error:
        message = _safe_error(error)
        logger.error("Research module %s failed: %s", mode, message)
        return (
            message,
            format_usage_status(global_state.LAST_USAGE_SUMMARY),
            f"❌ Error: {message}",
        )
    return (
        answer,
        format_usage_status(global_state.LAST_USAGE_SUMMARY),
        "✅ Successfully completed",
    )


def _new_run_log(mode):
    global LOG_FILE, PAPER_LOG
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    label = "paper" if mode == PAPER_MODE else "research"
    with tempfile.NamedTemporaryFile(
        prefix=f"{label}-{datetime.now():%Y%m%d-%H%M%S}-",
        suffix=".log",
        dir=LOG_DIR,
        delete=False,
    ) as stream:
        path = Path(stream.name)
    if mode == PAPER_MODE:
        PAPER_LOG = path
    else:
        LOG_FILE = path
    return path


def process_with_live_logs(question, reference, module_name):
    """Stream one run's conversation and usage to the browser."""
    mode = normalize_mode(module_name)
    messages, offset = [], 0

    def update(status, indicator):
        return (
            f"<span class='status-indicator status-{indicator}'></span> {escape(status)}",
            messages,
        )

    if error := validate_input(question, reference, mode):
        yield update(f"❌ Error: {error}", "error")
        return
    if not RUN_BUTTON_LOCK.acquire(blocking=False):
        yield update("❌ Error: Another research run is already in progress.", "error")
        return

    results = queue.Queue()

    def run():
        try:
            result = run_ai_researcher(question, reference, mode, log_path=path)
        except Exception:
            result = None, "", "❌ Error: The research worker exited without a result."
        finally:
            RUN_BUTTON_LOCK.release()
        results.put(result)

    try:
        path = _new_run_log(mode)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
    except (OSError, RuntimeError):
        RUN_BUTTON_LOCK.release()
        yield update("❌ Error: Could not start the run or create its log.", "error")
        return

    yield update("Processing...", "running")
    while True:
        try:
            answer, usage, status = results.get(timeout=1)
        except queue.Empty:
            if not worker.is_alive() and results.empty():
                yield update(
                    "❌ Error: The research worker exited without a result.", "error"
                )
                return
            messages, offset = get_latest_logs(messages, offset, path=path, mode=mode)
            tracker = global_state.ACTIVE_USAGE_TRACKER
            usage = (
                tracker.format_status_bar()
                if tracker is not None and tracker.calls
                else ""
            )
            yield update(
                f"Processing... | {usage}" if usage else "Processing...", "running"
            )
            continue

        messages, offset = get_latest_logs(
            messages, offset, path=path, mode=mode, final=True
        )
        indicator = "error" if status.startswith("❌") else "success"
        if indicator == "success" and mode != PAPER_MODE and isinstance(answer, str) and answer:
            messages.append({"role": "assistant", "content": answer})
        yield update(f"{status} | {usage}" if usage else status, indicator)
        return


def create_ui():
    html_options = (
        {"padding": False} if "padding" in signature(gr.HTML).parameters else {}
    )
    chat_options = (
        {"allow_tags": False}
        if "allow_tags" in signature(gr.Chatbot).parameters
        else {}
    )
    table_options = (
        {"static_columns": [2]}
        if "static_columns" in signature(gr.Dataframe).parameters
        else {"col_count": (3, "fixed")}
    )
    with gr.Blocks(analytics_enabled=False, title="AI-Researcher") as app:
        gr.HTML(
            f"""
            <div style="display:flex;align-items:center;gap:16px">
                <img src="{get_base64_image(LOGO)}" alt="AI-Researcher logo" width="80">
                <h1>AI-Researcher</h1>
            </div>
        """,
            **html_options,
        )
        with gr.Row():
            with gr.Column(scale=1):
                question_input = gr.Textbox(label="Prompt", lines=5, max_lines=10)
                reference_input = gr.Textbox(label="Reference", lines=5, max_lines=10)
                module_dropdown = gr.Dropdown(
                    list(MODULE_DESCRIPTIONS),
                    value=DETAILED_IDEA_MODE,
                    label="Select Mode",
                    interactive=True,
                )
                description = gr.Textbox(
                    label="Mode Description",
                    value=MODULE_DESCRIPTIONS[DETAILED_IDEA_MODE],
                    lines=3,
                    interactive=False,
                )
                run_button = gr.Button("Run", variant="primary")
                status = gr.HTML("Ready", **html_options)
                gr.Examples(
                    EXAMPLES,
                    [question_input, reference_input, module_dropdown],
                    cache_examples=False,
                )

            with gr.Column(scale=2):
                with gr.Tabs():
                    with gr.Tab("Conversation Record"):
                        chat = gr.Chatbot(
                            type="messages", label="Run Log", **chat_options
                        )
                        with gr.Row():
                            research_button = gr.Button("Extract research log files")
                            paper_log_button = gr.Button("Extract paper log files")
                            paper_button = gr.Button("Extract paper")
                        download = gr.File(label="Download", interactive=False)

                    with gr.Tab("Environment Variable Management", id="env-settings"):
                        gr.Markdown(
                            "Settings are saved in the project’s `.env`. Shell variables take precedence. "
                            "Add a row to create a variable, clear its name to delete it, or replace a saved "
                            "credential with a new value."
                        )
                        env_table = gr.Dataframe(
                            headers=ENV_HEADERS,
                            datatype=["str", "str", "html"],
                            type="pandas",
                            row_count=3,
                            label="API Keys and Environment Variables",
                            interactive=True,
                            **table_options,
                        )
                        original = gr.State([])
                        with gr.Row():
                            save_button = gr.Button("Save Changes", variant="primary")
                            refresh_button = gr.Button("Refresh List")
                        env_status = gr.HTML(**html_options)

        app.load(refresh_env_table, outputs=[env_table, original], queue=False)
        refresh_button.click(
            refresh_env_table, outputs=[env_table, original], queue=False
        )
        save_button.click(
            save_and_refresh_env_table,
            [env_table, original],
            [env_status, env_table, original],
            queue=False,
        )
        run_button.click(
            process_with_live_logs,
            [question_input, reference_input, module_dropdown],
            [status, chat],
        )
        module_dropdown.change(
            update_module_description, module_dropdown, description, queue=False
        )
        research_button.click(return_log_file, outputs=download, queue=False)
        paper_log_button.click(return_paper_log_file, outputs=download, queue=False)
        paper_button.click(return_paper_file, outputs=download, queue=False)
    return app.queue()


def file_access_paths():
    roots = (PROJECT_DIR / "benchmark" / "final", PROJECT_DIR / "paper_agent")
    categories = {
        path.name
        for root in roots
        if root.is_dir()
        for path in root.iterdir()
        if path.is_dir() and not path.name.startswith((".", "_"))
    }
    allowed = [str(LOG_DIR)]
    for category in sorted(categories):
        allowed.extend(
            str(base / category / "target_sections")
            for base in (PROJECT_DIR, PROJECT_DIR / "paper_agent")
        )
    blocked = [str(ENV_FILE), str(PROJECT_DIR / "paper_agent" / ".env")]
    return allowed, blocked


def main():
    host = os.getenv("WEB_HOST") or "127.0.0.1"
    try:
        port = int(os.getenv("WEB_PORT") or "7039")
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("WEB_PORT must be an integer between 1 and 65535.") from None
    init_env_file()
    allowed, blocked = file_access_paths()
    create_ui().launch(
        server_name=host,
        server_port=port,
        share=False,
        allowed_paths=allowed,
        blocked_paths=blocked,
        show_error=True,
        favicon_path=str(LOGO),
    )


if __name__ == "__main__":
    main()

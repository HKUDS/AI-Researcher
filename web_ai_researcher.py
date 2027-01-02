import base64
import logging
import os
import queue
import re
import shutil
import tempfile
import threading
from datetime import datetime
from functools import partial
from html import escape
from inspect import signature
from pathlib import Path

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
from dotenv.main import DotEnv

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
from research_agent.checkpoints import (
    CheckpointError,
    CheckpointNotFoundError,
    CheckpointStore,
    checkpoint_resume_overrides,
    validate_run_id,
)
from research_agent.diagnostics import credential_pattern, redact
from research_agent.harness import (
    AUTO_HARNESS,
    get_default_registry,
    list_harnesses,
    normalize_harness_name,
    parse_stage_selection,
    pipeline_stages,
    summarize_harness_config,
)
from research_agent.token_budget import (
    BudgetExceededError,
    TokenBudgetTracker,
    format_usage_status,
)
from research_agent.workflow_config import RUN_MODES, harness_workflow_options

logger = logging.getLogger(__name__)
LOG_DIR = PROJECT_DIR / "logs" / "webui"
LAUNCH_DIR = Path.cwd()
LOGO = PROJECT_DIR / "assets" / "logo.png"
LOG_FILE = None
PAPER_LOG = None
RUN_BUTTON_LOCK = threading.Lock()
LOG_POLL_SECONDS = 1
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
HARNESS_HEADERS = ["Name", "Available", "Capabilities", "Detail"]
CHECKPOINT_HEADERS = [
    "Run ID",
    "Status",
    "Harness",
    "Target",
    "Stages",
    "Tokens",
    "Updated",
]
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
        for key, value in DotEnv(init_env_file(), override=False, encoding="utf-8")
        .dict()
        .items()
        if value is not None
    }
    values.update({key: (value, "System") for key, value in os.environ.items()})
    return values


def _effective_env():
    return {key: value for key, (value, _) in load_env_vars().items()}


def _credentials(env):
    return credential_pattern(_file_settings(), env)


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
    settings = _file_settings()
    credentials = credential_pattern(settings, _effective_env())
    for key, value in sorted(settings.items()):
        guide = get_api_guide(key)
        if guide.startswith("https://"):
            guide = f'<a href="{escape(guide)}" target="_blank" rel="noopener noreferrer">Get API key</a>'
        rows.append(
            [key, MASKED if redact(value, credentials) != value else value, guide]
        )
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
            credentials = credential_pattern(current, _effective_env())
            updates = {}
            for key, value, _ in data.itertuples(index=False, name=None):
                name = "" if pd.isna(key) else str(key).strip()
                if not name:
                    continue
                _validate_env_name(name)
                if name in updates:
                    raise ValueError(f"{name} appears more than once.")
                value = "" if pd.isna(value) else str(value)
                if value == MASKED and (
                    is_credential(name)
                    or redact(current.get(name), credentials) != current.get(name)
                ):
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


def _status_html(message, indicator):
    return (
        f"<span class='status-indicator status-{indicator}'></span> {escape(message)}"
    )


def refresh_harness_status():
    """Report harness availability and the effective settings without running a CLI."""
    try:
        env = _effective_env()
        credentials = _credentials(env)
        checks = list_harnesses(env)
        rows = [
            [
                check["name"],
                "Yes" if check["available"] else "No",
                ", ".join(
                    key.replace("_", " ")
                    for key, enabled in check["capabilities"].items()
                    if enabled
                ),
                check["detail"],
            ]
            for check in checks
        ]
    except (OSError, ValueError):
        return (
            [],
            _status_html(
                "Could not read harness settings. Check your .env and shell settings.",
                "error",
            ),
            None,
            "",
            True,
            False,
        )

    rows = redact(rows, credentials)
    selection = None
    stages = redact(env.get("HARNESS_STAGES", ""), credentials)
    attach_mcp, allow_mcp_exec = True, False
    try:
        summary = summarize_harness_config(env)
        configured = summary["configured_harness"]
        effective = summary["effective_harness"] or "Unavailable"
        choices = (*get_default_registry().list_names(), AUTO_HARNESS)
        selection = configured if configured in choices else None
        binaries = ", ".join(
            f"{name}: {Path(info['binary']).name if info['binary'] else 'not found'}"
            for name, info in summary["detected_binaries"].items()
        )
        lines = [
            f"Configured harness: {configured}",
            f"Effective harness: {effective}",
            f"Detected binaries: {binaries}",
        ]
        options = harness_workflow_options(env)
        attach_mcp, allow_mcp_exec = options["attach_mcp"], options["allow_mcp_exec"]
    except ValueError as error:
        lines = [redact(str(error), credentials)]
    return (
        rows,
        "<p>" + "<br>".join(map(escape, redact(lines, credentials))) + "</p>",
        selection,
        stages,
        attach_mcp,
        allow_mcp_exec,
    )


def apply_harness_settings(selected_harness, stages_text, attach_mcp, allow_mcp_exec):
    """Save only the harness controls, then refresh both settings views."""
    try:
        harness = normalize_harness_name(selected_harness)
        stages = parse_stage_selection(stages_text)
        pipeline_stages(REFERENCE_IDEA_MODE, stages)
        updates = {
            "AGENT_HARNESS": harness,
            "HARNESS_ATTACH_MCP": str(bool(attach_mcp)).lower(),
            "HARNESS_MCP_ALLOW_EXEC": str(bool(allow_mcp_exec)).lower(),
        }
        if stages:
            updates["HARNESS_STAGES"] = ",".join(stages)
        with ENV_LOCK:
            removals = (
                ["HARNESS_STAGES"]
                if not stages and "HARNESS_STAGES" in _file_settings()
                else []
            )
            _write_env_changes(updates, removals)
        status = _status_html(
            "Harness settings saved to .env. Shell variables take precedence.",
            "success",
        )
    except ValueError as error:
        status = _status_html(f"Could not save harness settings. {error}", "error")
    except OSError:
        return (
            _status_html("Could not write .env.", "error"),
            *[gr.skip() for _ in range(8)],
        )
    return status, *refresh_harness_status(), *refresh_env_table()


def _safe_directory(path):
    """Resolve a settings path to a directory below the filesystem root."""
    try:
        path = (LAUNCH_DIR / Path(path).expanduser()).resolve()
    except (OSError, RuntimeError, ValueError):
        raise ValueError("The selected directory path could not be resolved.") from None
    if any(root.is_relative_to(path) for root in (Path.home().resolve(), PROJECT_DIR)):
        raise ValueError(
            "Choose a dedicated directory instead of a filesystem, home, or project root."
        )
    if path.exists() and not path.is_dir():
        raise ValueError("The selected path must be a directory.")
    return path


def _resolve_checkpoint_dir(checkpoint_dir_text: str | None = None) -> Path:
    value = (checkpoint_dir_text or "").strip() or get_env_var_value(
        "CHECKPOINT_DIR"
    ).strip()
    return _safe_directory(value or PROJECT_DIR / "checkpoints")


def _checkpoint_run_id(run_id):
    run_id = (run_id or "").strip()
    if not run_id:
        raise ValueError("Enter a checkpoint run ID.")
    validate_run_id(run_id)
    return run_id


def _checkpoint_store(directory, credentials):
    return CheckpointStore(directory, create=False, credentials=credentials)


def refresh_checkpoints_table(checkpoint_dir_text: str | None = None):
    credentials = None
    try:
        credentials = _credentials(_effective_env())
        directory = _resolve_checkpoint_dir(checkpoint_dir_text)
        database = directory / CheckpointStore.DB_FILENAME
        runs = []
        try:
            database.lstat()
            runs = _checkpoint_store(directory, credentials).list_runs()
        except (FileNotFoundError, CheckpointNotFoundError):
            pass
        rows = [
            [
                run["run_id"],
                run["status"],
                run["harness"],
                f"{run['category']} / {run['instance_id']}",
                f"{run['completed_stages']}/{run['total_stages']}",
                (run["usage"] or {}).get("total_tokens", 0),
                run["updated_at"],
            ]
            for run in runs
        ]
        message = (
            f"Found {len(rows)} saved checkpoint(s) in"
            if rows
            else "No saved checkpoints found in"
        )
        return redact(rows, credentials), _status_html(
            redact(f"{message} {directory}.", credentials), "success"
        )
    except (CheckpointError, OSError, ValueError) as error:
        return [], _status_html(redact(str(error), credentials), "error")


def _checkpoint_markdown(value, credentials):
    text = " ".join(redact(str(value), credentials).splitlines())
    return re.sub(r"([\\\x60*_\[\]~|])", r"\\\1", escape(text, quote=False))


def inspect_checkpoint_run(run_id: str, checkpoint_dir_text: str | None = None):
    credentials = None
    try:
        run_id = _checkpoint_run_id(run_id)
        credentials = _credentials(_effective_env())
        directory = _resolve_checkpoint_dir(checkpoint_dir_text)
        run = _checkpoint_store(directory, credentials).get_run(run_id)
    except (CheckpointError, OSError, ValueError) as error:
        return f"**Could not inspect checkpoint.** {_checkpoint_markdown(error, credentials)}"

    completed = [
        stage["stage"]
        for stage in run["stages"]
        if stage["status"] == "completed" and stage["exit_code"] == 0
    ]
    remaining = [
        stage
        for stage in (run["request"].get("stages") or ())
        if stage not in completed
    ]
    fields = {
        "Status": run["status"],
        "Harness": run["harness"],
        "Mode": run["mode"],
        "Target": f"{run['category']} / {run['instance_id']}",
        "Completed stages": ", ".join(completed) or "None",
        "Remaining stages": ", ".join(remaining) or "None",
        "Saved requests": run["request_count"],
    }
    if run["usage"]:
        fields["Usage"] = format_usage_status(
            {**TokenBudgetTracker().snapshot(), **run["usage"]}
        )
    if error := run["metadata"].get("error"):
        fields["Last error"] = error
    lines = [f"### Checkpoint {_checkpoint_markdown(run_id, credentials)}", ""]
    lines.extend(
        f"- **{label}** {_checkpoint_markdown(value, credentials)}"
        for label, value in fields.items()
    )
    if run["stages"]:
        lines.extend(("", "#### Stage files and artifacts", ""))
        for stage in run["stages"]:
            files = [stage["output_file"], *stage["artifacts"]]
            detail = ", ".join(filter(None, files)) or "No files recorded"
            lines.append(
                f"- **{_checkpoint_markdown(stage['stage'], credentials)}** {_checkpoint_markdown(detail, credentials)}"
            )
    return "\n".join(lines)


def delete_checkpoint_run(run_id: str, checkpoint_dir_text: str | None = None):
    credentials = None
    try:
        run_id = _checkpoint_run_id(run_id)
        credentials = _credentials(_effective_env())
        directory = _resolve_checkpoint_dir(checkpoint_dir_text)
        _checkpoint_store(directory, credentials).delete_run(run_id)
        status = _status_html(
            redact(f"Deleted checkpoint {run_id}.", credentials), "success"
        )
    except (CheckpointError, OSError, ValueError) as error:
        status = _status_html(redact(str(error), credentials), "error")
    rows, _ = refresh_checkpoints_table(checkpoint_dir_text)
    return rows, status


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
    message = "Paper PDF not found. Generate a paper for the selected category and instance first."
    try:
        env = _effective_env()
        latest = global_state.LAST_PAPER_PDF
        if latest:
            candidates = [Path(latest)]
        elif global_state.PAPER_FALLBACK_AVAILABLE:
            args = get_paper_selection(env)
            candidates = [
                root / args.instance_id.lower() / "iclr2025_conference.pdf"
                for root in _legacy_paper_roots(args.research_field)
            ]
        else:
            candidates = []
        for path in candidates:
            resolved = path.resolve()
            if (
                path.suffix.lower() == ".pdf"
                and resolved.suffix.lower() == ".pdf"
                and not _is_dotenv_path(path)
                and not _is_dotenv_path(resolved)
                and any(
                    resolved.is_relative_to(root) for root in _paper_output_roots(env)
                )
                and resolved.is_file()
            ):
                return str(resolved)
    except (OSError, ValueError, RuntimeError):
        raise gr.Error(message) from None
    raise gr.Error(message)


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


def _harness_log_line(line):
    if match := HARNESS_LOG.fullmatch(line):
        return f"**[{match[1]}]** {match[2]}"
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
            if content := _harness_log_line(stripped):
                messages.append({"role": "assistant", "content": content})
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
            content = "\n\n".join(_harness_log_line(line) or line for line in lines)
            messages.append({"role": "assistant", "content": content})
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
    try:
        return redact(str(error), _credentials(_effective_env()))
    except (OSError, ValueError):
        return "The run failed and its settings could not be read."


def run_ai_researcher(question, reference, module_name, *, log_path=None):
    mode = normalize_mode(module_name)
    if error := validate_input(question, reference, mode):
        return error, "", f"❌ Error: {error}"
    return _run_workflow(
        question, (reference or "").strip() or None, mode, log_path=log_path
    )


def _run_workflow(question, reference, mode, **options):
    try:
        answer = main_ai_researcher(question, reference, mode, **options)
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
    if error := validate_input(question, reference, mode):
        yield _status_html(f"❌ Error: {error}", "error"), []
        return
    yield from _stream_workflow(
        lambda: (mode, partial(run_ai_researcher, question, reference, mode))
    )


def _prepare_checkpoint_resume(run_id, checkpoint_dir_text):
    run_id = _checkpoint_run_id(run_id)
    env = _effective_env()
    directory = _resolve_checkpoint_dir(checkpoint_dir_text)
    saved = _checkpoint_store(directory, _credentials(env)).get_run(run_id)
    request = saved["request"]
    mode = normalize_mode(RUN_MODES.get(saved["mode"].lower(), saved["mode"]))
    if mode not in (DETAILED_IDEA_MODE, REFERENCE_IDEA_MODE):
        raise ValueError("The checkpoint does not contain a supported research mode.")
    run = partial(
        _run_workflow,
        request["idea"],
        request["references"],
        mode,
        saved_request=request,
        env_overrides=checkpoint_resume_overrides(saved, directory, env),
    )
    return mode, run


def resume_checkpoint_with_live_logs(
    run_id: str, checkpoint_dir_text: str | None = None
):
    """Resume a saved research run with the same streaming output as Run."""
    yield from _stream_workflow(
        partial(_prepare_checkpoint_resume, run_id, checkpoint_dir_text)
    )


def _stream_workflow(prepare):
    messages, offset = [], 0

    if not RUN_BUTTON_LOCK.acquire(blocking=False):
        yield (
            _status_html(
                "❌ Error: Another research run is already in progress.", "error"
            ),
            [],
        )
        return

    results = queue.Queue()

    def run():
        try:
            result = runner(log_path=path)
        except Exception:
            result = None, "", "❌ Error: The research worker exited without a result."
        finally:
            RUN_BUTTON_LOCK.release()
        results.put(result)

    started = False
    try:
        credentials = _credentials(_effective_env())
        mode, runner = prepare()
        try:
            path = _new_run_log(mode)
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            started = True
        except (OSError, RuntimeError):
            raise ValueError("Could not start the run or create its log.") from None
    except (CheckpointError, KeyError, OSError, ValueError) as error:
        message = (
            "The checkpoint is missing required settings."
            if isinstance(error, KeyError)
            else _safe_error(error)
        )
    finally:
        if not started:
            RUN_BUTTON_LOCK.release()
    if not started:
        yield _status_html(f"❌ Error: {message}", "error"), []
        return

    def update(status, indicator):
        return _status_html(redact(status, credentials), indicator), redact(
            messages, credentials
        )

    yield update("Processing...", "running")
    while True:
        try:
            answer, usage, status = results.get(timeout=LOG_POLL_SECONDS)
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
        if (
            indicator == "success"
            and mode != PAPER_MODE
            and isinstance(answer, str)
            and answer
        ):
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

                    with gr.Tab("Harnesses & Checkpoints"):
                        harness_status = gr.HTML(**html_options)
                        harness_table = gr.Dataframe(
                            headers=HARNESS_HEADERS,
                            datatype="str",
                            interactive=False,
                            label="Harness availability",
                        )
                        with gr.Row():
                            harness = gr.Dropdown(
                                [*get_default_registry().list_names(), AUTO_HARNESS],
                                label="Harness",
                                interactive=True,
                            )
                            stages = gr.Textbox(
                                label="Stages",
                                info="Comma-separated. Leave blank for the full workflow.",
                                placeholder="survey, idea, plan, implement, analyze",
                            )
                        with gr.Row():
                            attach_mcp = gr.Checkbox(
                                value=True, label="Attach scientific MCP tools"
                            )
                            allow_mcp_exec = gr.Checkbox(
                                label="Allow MCP host command execution"
                            )
                        with gr.Row():
                            apply_harness = gr.Button(
                                "Save Harness Settings", variant="primary"
                            )
                            refresh_harness = gr.Button("Refresh Harnesses")
                        harness_save_status = gr.HTML(**html_options)

                        checkpoint_dir = gr.Textbox(
                            label="Checkpoint directory",
                            placeholder="CHECKPOINT_DIR or checkpoints",
                        )
                        checkpoint_status = gr.HTML(**html_options)
                        checkpoint_table = gr.Dataframe(
                            headers=CHECKPOINT_HEADERS,
                            datatype="str",
                            interactive=False,
                            label="Saved checkpoints",
                        )
                        run_id = gr.Textbox(label="Run ID")
                        with gr.Row():
                            refresh_checkpoints = gr.Button("Refresh Checkpoints")
                            inspect_checkpoint = gr.Button("Inspect")
                            resume_checkpoint = gr.Button("Resume", variant="primary")
                            delete_checkpoint = gr.Button(
                                "Delete Checkpoint", variant="stop"
                            )
                        checkpoint_details = gr.Markdown()

        app.load(refresh_env_table, outputs=[env_table, original], queue=False)
        harness_inputs = [harness, stages, attach_mcp, allow_mcp_exec]
        harness_outputs = [harness_table, harness_status, *harness_inputs]
        checkpoint_inputs = [run_id, checkpoint_dir]
        checkpoint_outputs = [checkpoint_table, checkpoint_status]
        app.load(
            refresh_harness_status, outputs=harness_outputs, queue=False, api_name=False
        )
        app.load(
            refresh_checkpoints_table,
            checkpoint_dir,
            checkpoint_outputs,
            queue=False,
            api_name=False,
        )
        refresh_harness.click(
            refresh_harness_status, outputs=harness_outputs, queue=False
        )
        apply_harness.click(
            apply_harness_settings,
            harness_inputs,
            [harness_save_status, *harness_outputs, env_table, original],
            queue=False,
        )
        refresh_checkpoints.click(
            refresh_checkpoints_table, checkpoint_dir, checkpoint_outputs, queue=False
        )
        inspect_checkpoint.click(
            inspect_checkpoint_run, checkpoint_inputs, checkpoint_details, queue=False
        )
        delete_checkpoint.click(
            delete_checkpoint_run, checkpoint_inputs, checkpoint_outputs, queue=False
        )
        resume_checkpoint.click(
            resume_checkpoint_with_live_logs, checkpoint_inputs, [status, chat]
        )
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


def _legacy_paper_roots(category):
    return [
        base / category / "target_sections"
        for base in (PROJECT_DIR, PROJECT_DIR / "paper_agent")
    ]


def _paper_output_roots(env):
    roots = (PROJECT_DIR / "benchmark" / "final", PROJECT_DIR / "paper_agent")
    categories = {
        path.name
        for root in roots
        if root.is_dir()
        for path in root.iterdir()
        if path.is_dir() and not path.name.startswith((".", "_"))
    }
    try:
        categories.add(get_paper_selection(env).research_field)
    except ValueError:
        pass
    paths = [PROJECT_DIR / "research_agent" / "workplace_paper"]
    for category in sorted(categories):
        paths.extend(_legacy_paper_roots(category))
    # Keep standard output roots inside the checkout even if a directory is a symlink.
    paths = [path for path in paths if path.resolve() == path]
    for setting in ("LOCAL_ROOT", "PAPER_OUTPUT_DIR", "PAPER_WORKSPACE"):
        if value := env.get(setting, "").strip():
            try:
                path = _safe_directory(value)
                if setting == "PAPER_WORKSPACE":
                    path = path / "paper"
                if path.resolve() == path:
                    paths.append(path)
            except (OSError, ValueError, RuntimeError):
                continue
    return paths


def file_access_paths():
    allowed = [str(LOG_DIR), *map(str, _paper_output_roots(_effective_env()))]
    blocked = [str(ENV_FILE), str(PROJECT_DIR / "paper_agent" / ".env")]
    return list(dict.fromkeys(allowed)), blocked


def _is_dotenv_path(path):
    return any(
        part.lower() == ".env" or part.lower().startswith(".env.")
        for part in path.parts
    )


class _BlockDotenvDownloads:
    """Block dotenv files created after launch, including symlink aliases."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and (
            match := re.search(r"/file[=/](.+)$", scope["path"])
        ):
            from starlette.responses import Response

            path = Path(match[1])
            try:
                blocked = _is_dotenv_path(path) or _is_dotenv_path(path.resolve())
            except (OSError, ValueError, RuntimeError):
                blocked = True
            if blocked:
                await Response(status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _download_app_options():
    from starlette.middleware import Middleware

    return {"middleware": [Middleware(_BlockDotenvDownloads)]}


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
        app_kwargs=_download_app_options(),
        show_error=True,
        favicon_path=str(LOGO),
    )


if __name__ == "__main__":
    main()

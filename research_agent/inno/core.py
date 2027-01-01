# Standard library imports
import copy
import json
from inspect import isawaitable
from collections import defaultdict
from collections.abc import Mapping
from typing import List, Callable, Union
from datetime import datetime
# Local imports
import litellm
from litellm import ContextWindowExceededError, BadRequestError
from litellm.types.utils import Message as litellmMessage
from .util import function_to_json, debug_print, merge_chunk, pretty_print_messages
from .types import (
    Agent,
    AgentFunction,
    Message,
    ChatCompletionMessageToolCall,
    Function,
    Response,
    Result,
)
from litellm import completion, acompletion
from pathlib import Path
from .logger import MetaChainLogger, LoggerManager
from httpx import RemoteProtocolError, ConnectError
from litellm.exceptions import APIError
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type, 
    RetryCallState
)
from openai import AsyncOpenAI
from research_agent.response_utils import (
    first_completion_choice,
    message_tool_calls,
    parse_json_object,
    resolve_completion,
    response_field,
)
from research_agent.constant import NOT_SUPPORT_SENDER, MUST_ADD_USER, NOT_SUPPORT_FN_CALL, NOT_USE_FN_CALL
from research_agent.llm_config import build_completion_kwargs
from research_agent.checkpoints import CheckpointError, get_active_journal
from research_agent.token_budget import BudgetExceededError, TokenBudgetTracker, get_active_tracker
from research_agent.inno.fn_call_converter import convert_tools_to_description, convert_non_fncall_messages_to_fncall_messages, SYSTEM_PROMPT_SUFFIX_TEMPLATE, convert_fn_messages_to_non_fn_messages, interleave_user_into_messages
from research_agent.inno.memory.utils import encode_string_by_tiktoken, decode_tokens_by_tiktoken
import re

# litellm.set_verbose=True
# litellm.num_retries = 3

def should_retry_error(retry_state: RetryCallState):
    """检查是否应该重试错误
    
    Args:
        retry_state: RetryCallState对象，包含重试状态信息
        
    Returns:
        bool: 是否应该重试
    """
    if retry_state.outcome is None:
        return False
        
    exception = retry_state.outcome.exception()
    if exception is None or isinstance(exception, (BudgetExceededError, CheckpointError)):
        return False
        
    print(f"Caught exception: {type(exception).__name__} - {str(exception)}")
    
    # 匹配更多错误类型
    if isinstance(exception, (APIError, RemoteProtocolError, ConnectError)):
        return True
    
    # 通过错误消息匹配
    error_msg = str(exception).lower()
    return any([
        "connection error" in error_msg,
        "server disconnected" in error_msg,
        "eof occurred" in error_msg,
        "timeout" in error_msg,
        "rate limit" in error_msg,  # 添加 rate limit 错误检查
        "rate_limit_error" in error_msg,  # Anthropic 的错误类型
        "too many requests" in error_msg,  # HTTP 429 错误
        "overloaded" in error_msg,  # 添加 Anthropic overloaded 错误
        "overloaded_error" in error_msg,  # 添加 Anthropic overloaded 错误的另一种形式
        "负载已饱和" in error_msg,  # 添加中文错误消息匹配
        "error code: 429" in error_msg,  # 添加 HTTP 429 状态码匹配
        "context_length_exceeded" in error_msg  # 添加上下文长度超限错误匹配
    ])
__CTX_VARS_NAME__ = "context_variables"
logger = LoggerManager.get_logger()


def _history_message(message, sender):
    if isinstance(message, Mapping):
        serialized = dict(message)
    elif callable(model_dump_json := getattr(message, "model_dump_json", None)):
        serialized = json.loads(model_dump_json())
    else:
        serialized = {"role": response_field(message, "role", "assistant"), "content": response_field(message, "content")}
    calls = message_tool_calls(serialized) or message_tool_calls(message)
    if calls:
        serialized["tool_calls"] = []
        for call in calls:
            function = response_field(call, "function")
            if isinstance(call, Mapping) and isinstance(function, Mapping):
                serialized["tool_calls"].append(call)
            else:
                serialized["tool_calls"].append({
                    "id": response_field(call, "id"),
                    "type": response_field(call, "type", "function"),
                    "function": {
                        "name": response_field(function, "name"),
                        "arguments": response_field(function, "arguments"),
                    },
                })
    serialized.setdefault("role", "assistant")
    serialized.setdefault("content", None)
    serialized["sender"] = sender
    return serialized


def truncate_message(message: str) -> str:
    """按比例截断消息"""
    if not message:
        return message
    tokens = encode_string_by_tiktoken(message)
    # 假设每个字符平均对应1个token（这是个粗略估计）
    current_length = len(tokens)
    # 多截断一些以确保在token限制内
    max_length = 10000
    if current_length > max_length:
        return decode_tokens_by_tiktoken(tokens[:max_length])
    else:
        return message

class MetaChain:
    def __init__(
        self, log_path: Union[str, None, MetaChainLogger] = None,
        usage_tracker: TokenBudgetTracker | None = None,
    ):
        """
        log_path: path of log file, None
        """
        self.usage_tracker = usage_tracker
        if log_path is None and logger is not None:
            self.logger = logger
        elif isinstance(log_path, str) or log_path is None:
            self.logger = MetaChainLogger(log_path=log_path)
        else:
            self.logger = log_path
        if self.logger.log_path is None: self.logger.info("[Warning] Not specific log path, so log will not be saved", "...", title="Log Path", color="light_cyan3")
        else: self.logger.info("Log file is saved to", self.logger.log_path, "...", title="Log Path", color="light_cyan3")

    def _resolve_tracker(self) -> TokenBudgetTracker | None:
        return self.usage_tracker if self.usage_tracker is not None else get_active_tracker()

    def _record_completion(self, tracker, response, agent, params, journal=None, fingerprint=""):
        def commit(record=None, snapshot=None):
            journal.record_completion(
                "metachain", fingerprint, response, model=params["model"], source=agent.name,
                usage=vars(record) if record is not None else response_field(response, "usage"),
                usage_snapshot=snapshot,
            )

        if tracker is None:
            if journal is not None:
                commit()
            return
        tracker.record_response(
            response, model=params["model"], source=agent.name, messages=params["messages"],
            api_base=params.get("api_base"),
            log_call=lambda line: self.logger.info(line, title="Token Usage", color="cyan"),
            log_warning=lambda line: self.logger.info(line, title="Budget Warning", color="yellow"),
            commit=commit if journal is not None else None,
        )

    def get_chat_completion(
        self,
        agent: Agent,
        history: List,
        context_variables: dict,
        model_override: str,
        stream: bool,
        debug: bool,
    ) -> Message:
        context_variables = defaultdict(str, context_variables)
        instructions = (
            agent.instructions(context_variables)
            if callable(agent.instructions)
            else agent.instructions
        )
        if agent.examples:
            examples = agent.examples(context_variables) if callable(agent.examples) else agent.examples
            history = examples + history
        
        messages = [{"role": "system", "content": instructions}] + history
        # debug_print(debug, "Getting chat completion for...:", messages)
        
        tools = [function_to_json(f) for f in agent.functions]
        # hide context_variables from model
        for tool in tools:
            params = tool["function"]["parameters"]
            params["properties"].pop(__CTX_VARS_NAME__, None)
            if __CTX_VARS_NAME__ in params["required"]:
                params["required"].remove(__CTX_VARS_NAME__)

        create_model = model_override or agent.model
        create_params = {
            "messages": messages,
            "tools": tools or None,
            "tool_choice": agent.tool_choice,
            "stream": stream,
        }

        if create_model.startswith("mistral"):
            messages = create_params["messages"]
            for message in messages:
                if 'sender' in message:
                    del message['sender']
            create_params["messages"] = messages

        if tools and create_model.removeprefix("openai/").startswith("gpt"):
            create_params["parallel_tool_calls"] = agent.parallel_tool_calls

        create_params = build_completion_kwargs(create_model, extra_kwargs=create_params)
        tracker = self._resolve_tracker()
        journal = get_active_journal() if not stream else None
        fingerprint = journal.fingerprint(create_params) if journal is not None else ""
        if journal is not None:
            replay = journal.next_replay("metachain", fingerprint)
            if replay is not None:
                return replay
        if tracker is not None:
            tracker.check_budget()
        response = completion(**create_params)
        if (tracker is not None or journal is not None) and not stream and not isawaitable(response):
            self._record_completion(tracker, response, agent, create_params, journal, fingerprint)
        return response

    def handle_function_result(self, result, debug) -> Result:
        match result:
            case Result() as result:
                return result

            case Agent() as agent:
                return Result(
                    value=json.dumps({"assistant": agent.name}),
                    agent=agent,
                )
            case _:
                try:
                    return Result(value="" if result is None else str(result))
                except Exception as e:
                    error_message = f"Failed to cast response to string: {result}. Make sure agent functions return a string or Result object. Error: {str(e)}"
                    self.logger.info(error_message, title="Handle Function Result Error", color="red")
                    raise TypeError(error_message)

    def handle_tool_calls(
        self,
        tool_calls: List[ChatCompletionMessageToolCall],
        functions: List[AgentFunction],
        context_variables: dict,
        debug: bool,
        handle_mm_func: Callable[[], str] = None,
    ) -> Response:
        function_map = {f.__name__: f for f in functions}
        partial_response = Response(
            messages=[], agent=None, context_variables={})
        
        for tool_call in tool_calls:
            function = response_field(tool_call, "function")
            name = response_field(function, "name")
            call_id = response_field(tool_call, "id")
            # handle missing tool case, skip to next tool
            if name not in function_map:
                self.logger.info(f"Tool {name} not found in function map.", title="Tool Call Error", color="red")
                partial_response.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": name,
                        "content": f"[Tool Call Error] Error: Tool {name} not found.",
                    }
                )
                continue
            arguments = response_field(function, "arguments")
            args = parse_json_object(arguments, context=f"Tool {name} arguments")
            
            func = function_map[name]
            try:
                if args is None:
                    raise ValueError("Expected a JSON object for tool arguments. Use {} for a tool without arguments.")
                if __CTX_VARS_NAME__ in func.__code__.co_varnames:
                    args = {**args, __CTX_VARS_NAME__: context_variables}
                raw_result = func(**args)
            except (BudgetExceededError, CheckpointError):
                raise
            except Exception as e:
                self.logger.info(f"[Tool Call Error] The execution of tool {name} failed. Error: {e}", title="Tool Call Error", color="red")
                partial_response.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": name,
                        "content": f"[Tool Call Error] The execution of tool {name} failed. Error: {e}",
                    }
                )
                continue


            result: Result = self.handle_function_result(raw_result, debug)
    
            partial_response.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": name,
                    "content": result.value,
                }
            )
            self.logger.pretty_print_messages(partial_response.messages[-1])
            if result.image: 
                assert handle_mm_func, f"handle_mm_func is not provided, but an image is returned by tool call {name}({arguments})"
                partial_response.messages.append(
                {
                    "role": "user",
                    "content": [
                    # {"type":"text", "text":f"After take last action `{name}({tool_call.function.arguments})`, the image of current page is shown below. Please take next action based on the image, the current state of the page as well as previous actions and observations."},
                    {"type":"text", "text":handle_mm_func(name, arguments)},
                    {
                    "type":"image_url",
                        "image_url":{
                            "url":f"data:image/png;base64,{result.image}"
                        }
                    }
                ]
                }
                )
            # debug_print(debug, "Tool calling: ", json.dumps(partial_response.messages[-1], indent=4), log_path=log_path, title="Tool Calling", color="green")
            
            partial_response.context_variables.update(result.context_variables)
            if result.agent:
                partial_response.agent = result.agent

        return partial_response

    def run(
        self,
        agent: Agent,
        messages: List,
        context_variables: dict = {},
        model_override: str = None,
        stream: bool = False,
        debug: bool = True,
        max_turns: int = float("inf"),
        execute_tools: bool = True,
    ) -> Response:
        if stream:
            return self.run_and_stream(
                agent=agent,
                messages=messages,
                context_variables=context_variables,
                model_override=model_override,
                debug=debug,
                max_turns=max_turns,
                execute_tools=execute_tools,
            )
        active_agent = agent
        context_variables = copy.deepcopy(context_variables)
        history = copy.deepcopy(messages)
        init_len = len(messages)

        self.logger.info("Receiveing the task:", history[-1]['content'], title="Receive Task", color="green")

        while len(history) - init_len < max_turns and active_agent:

            # get completion with current history, agent
            completion = self.get_chat_completion(
                agent=active_agent,
                history=history,
                context_variables=context_variables,
                model_override=model_override,
                stream=stream,
                debug=debug,
            )
            choice = first_completion_choice(completion, synchronous=True)
            message = response_field(choice, "message")
            if message is None:
                self.logger.info("Model returned no message.", title="End Turn", color="yellow")
                break
            message = _history_message(message, active_agent.name)
            self.logger.pretty_print_messages(message)
            history.append(message)

            tool_calls = message_tool_calls(message)
            if not tool_calls or not execute_tools:
                self.logger.info("Ending turn.", title="End Turn", color="red")
                break
            # handle function calls, updating context_variables, and switching agents
            partial_response = self.handle_tool_calls(
                tool_calls, active_agent.functions, context_variables, debug, handle_mm_func=active_agent.handle_mm_func
            )
            history.extend(partial_response.messages)
            context_variables.update(partial_response.context_variables)
            if partial_response.agent:
                active_agent = partial_response.agent

        return Response(
            messages=history[init_len:],
            agent=active_agent,
            context_variables=context_variables,
        )
    @retry(
        stop=stop_after_attempt(6),
        wait=wait_exponential(multiplier=2, min=30, max=1200),
        retry=should_retry_error,
        before_sleep=lambda retry_state: print(f"Retrying... (attempt {retry_state.attempt_number})")
    )
    async def get_chat_completion_async(
        self,
        agent: Agent,
        history: List,
        context_variables: dict,
        model_override: str,
        stream: bool,
        debug: bool,
    ) -> Message:
        context_variables = defaultdict(str, context_variables)
        instructions = (
            agent.instructions(context_variables)
            if callable(agent.instructions)
            else agent.instructions
        )
        if agent.examples:
            examples = agent.examples(context_variables) if callable(agent.examples) else agent.examples
            history = examples + history
        
        messages = [{"role": "system", "content": instructions}] + history
        # debug_print(debug, "Getting chat completion for...:", messages)
        
        tools = [function_to_json(f) for f in agent.functions]
        # hide context_variables from model
        for tool in tools:
            params = tool["function"]["parameters"]
            params["properties"].pop(__CTX_VARS_NAME__, None)
            if __CTX_VARS_NAME__ in params["required"]:
                params["required"].remove(__CTX_VARS_NAME__)
        create_model = model_override or agent.model
        create_params = build_completion_kwargs(create_model, extra_kwargs={
            "messages": messages,
            "tools": tools or None,
            "tool_choice": agent.tool_choice,
            "stream": stream,
        })
        routed_model = create_params["model"]
        emulate_tool_calls = routed_model in NOT_USE_FN_CALL
        if not emulate_tool_calls:
            
            # assert litellm.supports_function_calling(model = create_model) == True, f"Model {create_model} does not support function calling, please set `FN_CALL=False` to use non-function calling mode"
            NO_SENDER_MODE = False
            for not_sender_model in NOT_SUPPORT_SENDER:
                if not_sender_model in create_model:
                    NO_SENDER_MODE = True
                    break

            if NO_SENDER_MODE:
                for message in messages:
                    if 'sender' in message:
                        del message['sender']

            if tools and create_model.removeprefix("openai/").startswith("gpt"):
                create_params["parallel_tool_calls"] = agent.parallel_tool_calls
        else:
            assert agent.tool_choice == "required", f"Non-function calling mode MUST use tool_choice = 'required' rather than {agent.tool_choice}"
            last_content = messages[-1].get("content") or ""
            tools_description = convert_tools_to_description(tools)
            tool_prompt = "\n[IMPORTANT] You MUST use the tools provided to complete the task.\n" + SYSTEM_PROMPT_SUFFIX_TEMPLATE.format(description=tools_description)
            if isinstance(last_content, list):
                last_content = [*last_content, {"type": "text", "text": tool_prompt}]
            else:
                last_content += tool_prompt
            messages[-1] = {**messages[-1], "content": last_content}
            NO_SENDER_MODE = False
            for not_sender_model in NOT_SUPPORT_SENDER:
                if not_sender_model in create_model:
                    NO_SENDER_MODE = True
                    break

            if NO_SENDER_MODE:
                for message in messages:
                    if 'sender' in message:
                        del message['sender']
            if routed_model in NOT_SUPPORT_FN_CALL:
                messages = convert_fn_messages_to_non_fn_messages(messages)
            if routed_model in MUST_ADD_USER and messages[-1]["role"] != "user":
                # messages.append({"role": "user", "content": "Please think twice and take the next action according to your previous actions and observations."})
                messages = interleave_user_into_messages(messages)
            create_params.pop("tools", None)
            create_params.pop("tool_choice", None)
            create_params["messages"] = messages
        tracker = self._resolve_tracker()
        journal = get_active_journal() if not stream else None
        fingerprint = journal.fingerprint(create_params) if journal is not None else ""
        completion_response = journal.next_replay("metachain", fingerprint) if journal is not None else None
        if completion_response is None:
            if tracker is not None:
                tracker.check_budget()
            completion_response = await resolve_completion(acompletion(**create_params))
            if (tracker is not None or journal is not None) and not stream:
                self._record_completion(tracker, completion_response, agent, create_params, journal, fingerprint)
        if emulate_tool_calls:
            choice = first_completion_choice(completion_response)
            message = response_field(choice, "message")
            if message is None:
                return completion_response
            last_message = [{"role": "assistant", "content": response_field(message, "content")}]
            converted_message, = convert_non_fncall_messages_to_fncall_messages(last_message, tools)
            if isinstance(choice, dict) and journal is None:
                choice["message"] = converted_message
            else:
                # Build the same message shape from fresh objects and replayed dictionaries.
                message = litellmMessage(
                    content=converted_message["content"], role="assistant",
                    tool_calls=[ChatCompletionMessageToolCall(**call) for call in message_tool_calls(converted_message)],
                )
                if isinstance(choice, dict):
                    choice["message"] = message
                else:
                    choice.message = message
        return completion_response

    async def try_completion_with_truncation(self, agent, history, context_variables, model_override, stream, debug):
        try:
            return await self.get_chat_completion_async(
                agent=agent,
                history=history,
                context_variables=context_variables,
                model_override=model_override,
                stream=stream,
                debug=debug,
            )
        except (ContextWindowExceededError, BadRequestError) as e:
            error_msg = str(e)
            # 检查是否是上下文长度超限错误
            if "context length" in error_msg.lower() or "context_length_exceeded" in error_msg:
                # 提取超出的token数量
                # match = re.search(r'resulted in (\d+) tokens.*maximum context length is (\d+)', error_msg)
                # if match:
                # current_tokens = int(match.group(1))
                # max_tokens = int(match.group(2))
                
                # 修改最后一条消息
                if history and len(history) > 0:
                    last_message = history[-1]
                    if isinstance(last_message.get('content'), str):
                        last_message['content'] = truncate_message(
                            last_message['content'],
                        )
                        self.logger.info(
                            f"消息已截断以适应上下文长度限制", 
                            title="Message Truncated", 
                            color="yellow"
                        )
                        # 重试一次
                        return await self.get_chat_completion_async(
                            agent=agent,
                            history=history,
                            context_variables=context_variables,
                            model_override=model_override,
                            stream=stream,
                            debug=debug,
                        )
            # 如果不是上下文长度问题或无法处理，则重新抛出异常
            raise e
    
    async def run_async(
        self,
        agent: Agent,
        messages: List,
        context_variables: dict = {},
        model_override: str = None,
        stream: bool = False,
        debug: bool = True,
        max_turns: int = float("inf"),
        execute_tools: bool = True,
    ) -> Response:
        assert stream == False, "Async run does not support stream"
        active_agent = agent
        enter_agent = agent
        requested_tool = False
        context_variables = copy.deepcopy(context_variables)
        history = copy.deepcopy(messages)
        init_len = len(messages)

        self.logger.info("Receiveing the task:", history[-1]['content'], title="Receive Task", color="green")

        while len(history) - init_len < max_turns and active_agent:

            # get completion with current history, agent
            try:
                completion_response = await self.try_completion_with_truncation(
                    agent=active_agent,
                    history=history,
                    context_variables=context_variables,
                    model_override=model_override,
                    stream=stream,
                    debug=debug,
                )
                choice = first_completion_choice(completion_response)
                message = response_field(choice, "message")
            except CheckpointError:
                raise
            except BudgetExceededError as error:
                self.logger.info(str(error), title="Budget Exceeded", color="red")
                raise
            except Exception as e:
                self.logger.info(f"Error: {e}", title="Error", color="red")
                history.append({"role": "error", "content": f"Error: {e}"})
                break
            if message is None:
                self.logger.info("Model returned no message.", title="End Turn", color="yellow")
                break
            message = _history_message(message, active_agent.name)
            self.logger.pretty_print_messages(message)
            history.append(message)

            tool_calls = message_tool_calls(message)
            content = message.get("content")
            if not execute_tools:
                break
            if not tool_calls and (not content or isinstance(content, str) and not content.strip()):
                self.logger.info("Ending turn without a final answer.", title="End Turn", color="yellow")
                break
            if not tool_calls and enter_agent.tool_choice != "required" and active_agent.name == enter_agent.name:
                self.logger.info("Ending turn.", title="End Turn", color="red")
                break

            if tool_calls:
                requested_tool = False
                try:
                    partial_response = self.handle_tool_calls(
                        tool_calls, active_agent.functions, context_variables, debug, handle_mm_func=active_agent.handle_mm_func
                    )
                except CheckpointError:
                    raise
                except BudgetExceededError as error:
                    self.logger.info(str(error), title="Budget Exceeded", color="red")
                    raise
                except Exception as e:
                    self.logger.info(f"Error: {e}", title="Error", color="red")
                    history.append({"role": "error", "content": f"Error: {e}"})
                    break
            else:
                if requested_tool:
                    self.logger.info("Model returned text after a tool-use reminder.", title="End Turn", color="yellow")
                    break
                requested_tool = True
                partial_response = Response(messages=[{"role": "user", "content": "Please use the tools provided to complete the task."}])
            history.extend(partial_response.messages)
            context_variables.update(partial_response.context_variables)
            if (
                tool_calls
                and enter_agent.tool_choice == "required"
                and partial_response.messages[0]["name"] in {"case_resolved", "case_not_resolved"}
            ):
                result = partial_response.messages[0]
                if not result["content"].startswith("[Tool Call Error]"):
                    self.logger.info(f"Ending turn with {result['name']}.", title="End Turn", color="red")
                    break
            if partial_response.agent:
                active_agent = partial_response.agent

        return Response(
            messages=history[init_len:],
            agent=active_agent,
            context_variables=context_variables,
        )

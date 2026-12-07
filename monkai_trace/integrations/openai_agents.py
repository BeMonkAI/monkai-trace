"""OpenAI Agents framework integration for MonkAI"""

import asyncio
import json
import logging
import re
import uuid
from typing import Any, Optional, Dict, List
from datetime import datetime

logger = logging.getLogger(__name__)

# Default chunk_size of MonkAIClient.upload_records_batch; maps a failure chunk_index back to records.
_UPLOAD_CHUNK_SIZE = 100
# ponytail: fixed cap on records kept for retry; make it a constructor arg if anyone needs to tune it.
_MAX_RETRY_RECORDS = 1000
# A 4xx answer (bad namespace, validation) fails again on retry, so those records are dropped.
_PERMANENT_ERROR = re.compile(r"^4\d\d\b")

try:
    from agents import RunHooks, Agent, Tool
    from agents.run_context import RunContextWrapper
    OPENAI_AGENTS_AVAILABLE = True
except ImportError:
    OPENAI_AGENTS_AVAILABLE = False
    # Dummy classes for type hints when agents not installed
    RunHooks = object
    Agent = Any
    Tool = Any
    RunContextWrapper = Any

from ..client import MonkAIClient
from ..exceptions import MonkAIRecordDiscardedError
from ..models import ConversationRecord, Message, Transfer, TokenUsage
from ..session_manager import SessionManager, PersistentSessionManager
from functools import wraps


def _model_id(model: Any) -> Optional[str]:
    """Model id string for an Agent.model value (str or SDK Model object).

    SDK Model objects (OpenAIResponsesModel, OpenAIChatCompletionsModel, LitellmModel)
    keep the id in ``.model``. LiteLLM ids carry a routing prefix ("anthropic/claude-x")
    that is dropped so the Hub prices it by the bare id. Unknown objects -> None, never a repr.
    """
    if model is None or isinstance(model, str):
        return model
    model_id = getattr(model, "model", None)
    if not isinstance(model_id, str):
        return None
    if "litellm" in type(model).__module__:
        return model_id.rsplit("/", 1)[-1]
    return model_id


class MonkAIRunHooks(RunHooks):
    """
    OpenAI Agents RunHooks integration for MonkAI.
    
    Automatically tracks:
    - Agent conversations with full token segmentation
    - Multi-agent handoffs
    - Tool calls
    - Per-agent usage statistics
    
    Usage:
        hooks = MonkAIRunHooks(
            tracer_token="tk_your_token",
            namespace="customer-support"
        )
        result = await Runner.run(agent, "Hello", hooks=hooks)
    """
    
    def __init__(
        self,
        tracer_token: str,
        namespace: str,
        auto_upload: bool = True,
        estimate_system_tokens: bool = True,
        batch_size: int = 10,
        session_manager: Optional[SessionManager] = None,
        inactivity_timeout: int = 120,
        persistent_sessions: bool = False,
        capture_tool_arguments: bool = True
    ):
        """
        Initialize MonkAI tracking hooks.
        
        Args:
            tracer_token: Your MonkAI tracer token
            namespace: Namespace for all tracked conversations
            auto_upload: Automatically upload after agent_end (default: True)
            estimate_system_tokens: Estimate process_tokens from instructions (default: True)
            batch_size: Number of records to batch before upload
            session_manager: Custom SessionManager instance (optional)
            inactivity_timeout: Seconds of inactivity before new session (default: 120)
            persistent_sessions: Use server-side session persistence (default: False).
                When True, sessions are resolved via the MonkAI backend database,
                ensuring continuity across stateless environments (REST APIs, serverless).
            capture_tool_arguments: Record function tool call arguments in
                ``tool_calls[].arguments`` of the "Calling tool" message (default: True).
                Arguments go through the same anonymization as message content;
                set False to never send them.
        """
        if not OPENAI_AGENTS_AVAILABLE:
            raise ImportError(
                "openai-agents-python is required for this integration. "
                "Install it with: pip install openai-agents-python"
            )
        
        self.client = MonkAIClient(tracer_token=tracer_token)
        self.namespace = namespace
        self.auto_upload = auto_upload
        self.estimate_system_tokens = estimate_system_tokens
        self.batch_size = batch_size
        self.capture_tool_arguments = capture_tool_arguments

        # Session management
        if session_manager:
            self.session_manager = session_manager
        elif persistent_sessions:
            self.session_manager = PersistentSessionManager(
                client=self.client,
                inactivity_timeout=inactivity_timeout
            )
            logger.info(f"Using PersistentSessionManager (timeout: {inactivity_timeout}s)")
        else:
            self.session_manager = SessionManager(inactivity_timeout)
        
        self._current_user_id: Optional[str] = None
        self._external_user_name: Optional[str] = None
        self._external_user_channel: Optional[str] = None
        self._metadata: Optional[Dict[str, Any]] = None
        
        # Track conversation state
        self._current_session: Optional[str] = None
        # Per-run session for runs without user_id (never shared across runs)
        self._anonymous_session: Optional[str] = None
        self._warned_anonymous: bool = False
        self._messages: List[Message] = []
        self._transfers: List[Transfer] = []
        self._system_prompt_tokens: int = 0
        self._context_tokens: int = 0
        self._batch_buffer: List[ConversationRecord] = []
        self._pending_user_input: Optional[str] = None
        self._user_input: Optional[str] = None
        self._skip_auto_flush: bool = False
        # Per-agent usage of the current turn, from on_llm_end: name -> [agent, input, output]
        self._agent_usage: Dict[str, list] = {}
        # Last handoff made by each agent in the current turn: name -> handoff Message
        self._handoff_msgs: Dict[str, Message] = {}

    async def on_agent_start(
        self,
        context: RunContextWrapper,
        agent: Agent
    ) -> None:
        """Called when agent starts processing"""
        logger.debug(f"Agent '{agent.name}' started")
        
        # Estimate system prompt tokens if enabled
        if self.estimate_system_tokens and hasattr(agent, 'instructions') and agent.instructions:
            # Rough estimate: ~4 chars per token
            self._system_prompt_tokens = len(agent.instructions) // 4
        
        # Determinar user_id (priority: context > attribute > default)
        user_id = None
        if hasattr(context, 'user_id') and context.user_id:
            user_id = context.user_id
        elif self._current_user_id:
            user_id = self._current_user_id
        
        if user_id:
            # Get or create session with timeout logic
            self._current_session = self.session_manager.get_or_create_session(
                user_id=user_id,
                namespace=self.namespace
            )
        else:
            # Without user_id there is no safe way to tell users apart, so each
            # run gets its own session (handoffs inside the run reuse it).
            if not self._warned_anonymous:
                logger.warning(
                    "MonkAIRunHooks: no user_id set; each run gets its own session. "
                    "Call set_user_id() to group turns of the same user."
                )
                self._warned_anonymous = True
            if not self._anonymous_session:
                self._anonymous_session = f"{self.namespace}-anonymous-{uuid.uuid4().hex}"
            self._current_session = self._anonymous_session
            user_id = "anonymous"
        
        logger.debug(f"Session: {self._current_session} (user: {user_id})")
        
        # Extract user message - most efficient approach
        user_message_content = None
        
        # Priority 1: Use stored pending input (set via set_user_input method)
        if self._pending_user_input:
            user_message_content = self._pending_user_input
            self._pending_user_input = None  # Clear after use
        
        # Priority 2: Check context.input (if available)
        elif hasattr(context, 'input') and context.input:
            user_message_content = str(context.input)
        
        # Priority 3: Check context.messages list (if available)
        elif hasattr(context, 'messages') and context.messages:
            # Look for the first user message
            for msg in context.messages:
                if hasattr(msg, 'role') and msg.role == 'user':
                    user_message_content = msg.content if hasattr(msg, 'content') else str(msg)
                    break
                elif isinstance(msg, dict) and msg.get('role') == 'user':
                    user_message_content = msg.get('content', str(msg))
                    break
        
        # Priority 4: Check context.context (nested context)
        elif hasattr(context, 'context') and context.context:
            nested = context.context
            if hasattr(nested, 'input') and nested.input:
                user_message_content = str(nested.input)
            elif hasattr(nested, 'messages') and nested.messages:
                for msg in nested.messages:
                    if hasattr(msg, 'role') and msg.role == 'user':
                        user_message_content = msg.content if hasattr(msg, 'content') else str(msg)
                        break
        
        # Add user message if found
        if user_message_content:
            self._user_input = user_message_content  # Store for later use in on_agent_end
            self._messages.append(Message(
                role="user",
                content=user_message_content,
                sender="user"
            ))
            logger.debug(f"Captured user message: {user_message_content[:50]}...")
        elif not self._user_input:  # after a handoff the first agent already captured it
            logger.warning("No user message captured. Consider using hooks.set_user_input() or MonkAIRunHooks.run_with_tracking()")
    
    def set_user_input(self, user_input: str) -> None:
        """
        Set the user input before running the agent.
        This is the most reliable way to capture the initial user message.
        
        Usage:
            hooks = MonkAIRunHooks(...)
            hooks.set_user_input("Hello, how can you help?")
            result = await Runner.run(agent, "Hello, how can you help?", hooks=hooks)
        """
        self._pending_user_input = user_input
    
    def set_user_id(self, user_id: str) -> None:
        """
        Define user_id para gerenciamento de sessão e identificação no dashboard.
        Este ID será salvo como external_user_id e exibido no painel de conversas.
        Deve ser chamado ANTES de agent_start.
        
        Usage:
            hooks = MonkAIRunHooks(...)
            hooks.set_user_id("user-12345")  # ID do MongoDB, WhatsApp, etc.
            result = await Runner.run(agent, "Hello", hooks=hooks)
        """
        self._current_user_id = user_id
    
    def set_user_name(self, user_name: str) -> None:
        """
        Define o nome legível do usuário (ex: João Silva).
        Este nome será exibido no dashboard de conversas ao invés de "Usuário".
        Deve ser chamado ANTES de agent_start.
        
        Usage:
            hooks = MonkAIRunHooks(...)
            hooks.set_user_id("user-12345")
            hooks.set_user_name("João Silva")
            hooks.set_user_channel("whatsapp")
            result = await Runner.run(agent, "Hello", hooks=hooks)
        """
        self._external_user_name = user_name
    
    def set_user_channel(self, channel: str) -> None:
        """
        Define o canal de origem do usuário (whatsapp, web, telegram, etc.).
        Será exibido no dashboard de conversas junto ao external_user_id.
        
        Usage:
            hooks = MonkAIRunHooks(...)
            hooks.set_user_id("user-12345")
            hooks.set_user_channel("whatsapp")
            result = await Runner.run(agent, "Hello", hooks=hooks)
        """
        self._external_user_channel = channel

    def set_metadata(self, metadata: Optional[Dict[str, Any]]) -> None:
        """Context sent on every record of the next turns, e.g. an experiment label.

        Usage:
            hooks.set_metadata({"label": "teste.21", "variant": "A"})
        ``None`` clears it. The Hub keeps only ``label`` and ``variant``.
        """
        self._metadata = dict(metadata) if metadata else None

    @property
    def metadata(self) -> Optional[Dict[str, Any]]:
        """Copy of the metadata set by :meth:`set_metadata`, or ``None``."""
        return dict(self._metadata) if self._metadata else None

    async def on_agent_end(
        self,
        context: RunContextWrapper,
        agent: Agent,
        output: Any
    ) -> None:
        """Called when agent completes - upload conversation to MonkAI"""
        logger.debug(f"Agent '{agent.name}' ended")
        
        # Capture internal tools from response raw_items (web_search, file_search, etc.)
        self._capture_internal_tools(output, context, agent.name)
        
        # Extract usage statistics
        usage = getattr(context, 'usage', None)
        if usage is None:
            logger.warning(f"context.usage is None for '{agent.name}'")
            # Create token usage with defaults
            token_usage = TokenUsage(
                input_tokens=0,
                output_tokens=0,
                process_tokens=self._system_prompt_tokens,
                memory_tokens=self._context_tokens
            )
        else:
            token_usage = TokenUsage.from_openai_agents_usage(
                usage,
                system_prompt_tokens=self._system_prompt_tokens,
                context_tokens=self._context_tokens
            )

        # Handoff turn: context.usage is cumulative across agents, so each agent that
        # called the LLM gets its own record with its own tokens and model.
        handoff_records = [
            self._intermediate_record(name, *entry)
            for name, entry in self._agent_usage.items()
            if name != agent.name
        ]
        if handoff_records:
            _, own_input, own_output = self._agent_usage.get(agent.name, (agent, 0, 0))
            token_usage = TokenUsage(
                input_tokens=own_input,
                output_tokens=own_output,
                process_tokens=self._system_prompt_tokens,
                memory_tokens=self._context_tokens,
            )

        # Build messages list - ensure we have user and assistant messages
        messages = self._messages.copy() if self._messages else []
        
        # Ensure we have user message (guarantee from on_agent_end)
        has_user_message = any(
            msg.role == 'user' if isinstance(msg, Message) else 
            msg.get('role') == 'user' if isinstance(msg, dict) else False 
            for msg in messages
        )
        
        # Add user message if not present but we have _user_input
        if not has_user_message and self._user_input:
            messages.insert(0, Message(role="user", content=self._user_input, sender="user"))
            logger.debug(f"Added user message from backup: {self._user_input[:50]}...")
        
        # Ensure we have assistant message
        has_assistant_message = any(
            msg.role == 'assistant' if isinstance(msg, Message) else 
            msg.get('role') == 'assistant' if isinstance(msg, dict) else False 
            for msg in messages
        )
        
        if not has_assistant_message:
            messages.append(Message(role="assistant", content=str(output), sender=agent.name))
        
        model_name = _model_id(getattr(agent, 'model', None))

        # Create conversation record with external_user_id from set_user_id()
        record = ConversationRecord(
            namespace=self.namespace,
            agent=agent.name,
            session_id=self._current_session,
            msg=messages,
            input_tokens=token_usage.input_tokens,
            output_tokens=token_usage.output_tokens,
            process_tokens=token_usage.process_tokens,
            memory_tokens=token_usage.memory_tokens,
            total_tokens=token_usage.total_tokens,
            transfers=self._transfers.copy() if self._transfers else None,
            inserted_at=datetime.utcnow().isoformat(),
            external_user_id=self._current_user_id,  # ID do usuário definido via set_user_id()
            external_user_name=self._external_user_name,  # Nome do usuário definido via set_user_name()
            external_user_channel=self._external_user_channel,  # Canal definido via set_user_channel()
            model=model_name,
            metadata=self._metadata,
        )
        
        # Upload or batch (final record last: run_with_tracking appends internal tools to it)
        if self.auto_upload:
            self._batch_buffer.extend(handoff_records)
            self._batch_buffer.append(record)
            # Skip auto-flush if using run_with_tracking (will flush after capturing internal tools)
            if not self._skip_auto_flush and len(self._batch_buffer) >= self.batch_size:
                await self._flush_batch()
        
        # Reset state for next conversation
        self._messages.clear()
        self._transfers.clear()
        self._system_prompt_tokens = 0
        self._context_tokens = 0
        self._user_input = None
        self._anonymous_session = None
        self._agent_usage.clear()
        self._handoff_msgs.clear()

        logger.info(f"Tracked {token_usage.total_tokens} tokens for '{agent.name}'")

    def _intermediate_record(
        self, name: str, agent: Agent, input_tokens: int, output_tokens: int
    ) -> ConversationRecord:
        """Record for an agent that handed off mid-turn: its own tokens and model.

        msg is a single assistant message (no user message, so the Hub does not count it
        as a human turn); the handoff timestamp keeps it unique for the Hub's content dedup.
        """
        handoff = self._handoff_msgs.get(name)
        msg = Message(
            role="assistant",
            content=handoff.content if handoff else f"{name} encaminhou a conversa",
            sender=name,
            tool_calls=handoff.tool_calls if handoff else [{
                "name": "transfer_to_agent",
                "arguments": {"from_agent": name, "timestamp": datetime.utcnow().isoformat()},
            }],
        )
        instructions = getattr(agent, 'instructions', None)
        usage = TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            process_tokens=(
                len(instructions) // 4
                if self.estimate_system_tokens and isinstance(instructions, str)
                else 0
            ),
        )
        return ConversationRecord(
            namespace=self.namespace,
            agent=name,
            session_id=self._current_session,
            msg=[msg],
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            process_tokens=usage.process_tokens,
            memory_tokens=usage.memory_tokens,
            total_tokens=usage.total_tokens,
            inserted_at=datetime.utcnow().isoformat(),
            external_user_id=self._current_user_id,
            external_user_name=self._external_user_name,
            external_user_channel=self._external_user_channel,
            model=_model_id(getattr(agent, 'model', None)),
            metadata=self._metadata,
        )

    async def on_llm_end(self, context: RunContextWrapper, agent: Agent, response: Any) -> None:
        """Accumulate this LLM call's usage under the agent that made it."""
        usage = getattr(response, 'usage', None)
        if usage is None:
            return
        entry = self._agent_usage.setdefault(agent.name, [agent, 0, 0])
        entry[1] += getattr(usage, 'input_tokens', 0) or 0
        entry[2] += getattr(usage, 'output_tokens', 0) or 0
    
    async def on_handoff(
        self,
        context: RunContextWrapper,
        from_agent: Agent,
        to_agent: Agent
    ) -> None:
        """Called when agent hands off to another agent"""
        logger.info(f"Handoff: {from_agent.name} -> {to_agent.name}")
        
        timestamp = datetime.utcnow().isoformat()
        
        # Track the transfer
        transfer = Transfer(
            from_agent=from_agent.name,
            to_agent=to_agent.name,
            timestamp=timestamp
        )
        self._transfers.append(transfer)
        
        # Also create a tool message for the handoff (for frontend visualization)
        handoff_msg = Message(
            role="tool",
            content=f"Transferindo conversa para {to_agent.name}",
            sender=from_agent.name,
            tool_name="transfer_to_agent",
            tool_calls=[{
                "name": "transfer_to_agent",
                "arguments": {
                    "from_agent": from_agent.name,
                    "to_agent": to_agent.name,
                    "timestamp": timestamp
                }
            }]
        )
        self._messages.append(handoff_msg)
        self._handoff_msgs[from_agent.name] = handoff_msg

    async def on_tool_start(
        self,
        context: RunContextWrapper,
        agent: Agent,
        tool: Tool
    ) -> None:
        """Called when tool execution starts"""
        logger.debug(f"Tool '{tool.name}' started by {agent.name}")

        # Function tools get a ToolContext carrying the raw JSON arguments
        # (older SDKs pass a plain RunContextWrapper without them). The client
        # anonymizes tool_calls[].arguments before upload, same as content.
        tool_calls = None
        raw_args = getattr(context, 'tool_arguments', None) if self.capture_tool_arguments else None
        if isinstance(raw_args, str):
            try:
                arguments = json.loads(raw_args) if raw_args else {}
            except ValueError:
                arguments = raw_args
            tool_calls = [{
                "name": tool.name,
                "type": "function_call",
                "id": getattr(context, 'tool_call_id', None),
                "arguments": arguments,
            }]

        # Track as a message
        self._messages.append(Message(
            role="tool",
            content=f"Calling tool: {tool.name}",
            sender=agent.name,
            tool_name=tool.name,
            tool_calls=tool_calls
        ))
    
    async def on_tool_end(
        self,
        context: RunContextWrapper,
        agent: Agent,
        tool: Tool,
        result: str
    ) -> None:
        """Called when tool execution completes"""
        logger.debug(f"Tool '{tool.name}' completed")
        
        # Track tool result
        self._messages.append(Message(
            role="tool",
            content=result,
            sender=agent.name,
            tool_name=tool.name
        ))
    
    async def on_llm_start(
        self,
        context: RunContextWrapper,
        agent: Agent,
        instructions: str,
        input_data: Any
    ) -> None:
        """
        Called when LLM is about to be called - capture user message.
        This hook provides direct access to input_data which contains the user message.
        """
        # The input_data parameter contains the user's message directly!
        if input_data and not self._user_input:
            # Convert input_data to string if needed
            if isinstance(input_data, str):
                self._user_input = input_data
            elif isinstance(input_data, list):
                # If it's a list, find user messages
                for item in input_data:
                    if isinstance(item, dict) and item.get('role') == 'user':
                        self._user_input = item.get('content', str(item))
                        break
                    elif hasattr(item, 'role') and getattr(item, 'role') == 'user':
                        self._user_input = getattr(item, 'content', str(item))
                        break
            else:
                self._user_input = str(input_data)
            
            # Add to messages list if not already there
            if self._user_input:
                has_user = any(
                    m.role == 'user' if isinstance(m, Message) else 
                    m.get('role') == 'user' if isinstance(m, dict) else False 
                    for m in self._messages
                )
                if not has_user:
                    self._messages.append(Message(role="user", content=self._user_input, sender="user"))
                    logger.debug(f"Captured user message from on_llm_start: {self._user_input[:50]}...")
    
    def _capture_internal_tools(self, output: Any, context: RunContextWrapper, agent_name: str) -> None:
        """
        Capture OpenAI internal tools from response raw_items.
        These tools (web_search, file_search, code_interpreter) don't trigger on_tool_start/end hooks.
        
        Handles multiple structures:
        1. Direct internal tool items: item.type == 'web_search_call'
        2. Wrapped in ToolCallItem: item.type == 'tool_call_item' with item.raw_item.type == 'web_search_call'
        3. web_searches array on output object
        4. new_items array on output (RunResult)
        5. Nested in output.output for streaming results
        """
        internal_tool_types = {
            'web_search_call': 'web_search',
            'file_search_call': 'file_search',
            'code_interpreter_call': 'code_interpreter',
            'computer_call': 'computer_use',
        }
        
        raw_items = None
        
        # Try to get raw_items from various locations
        if hasattr(output, 'raw_items') and output.raw_items:
            raw_items = output.raw_items
        elif hasattr(output, 'new_items') and output.new_items:
            raw_items = output.new_items
        elif hasattr(output, 'items') and output.items:
            raw_items = output.items
        elif hasattr(context, 'response') and context.response and hasattr(context.response, 'raw_items') and context.response.raw_items:
            raw_items = context.response.raw_items
        elif hasattr(output, 'output') and output.output:
            nested = output.output
            if hasattr(nested, 'raw_items') and nested.raw_items:
                raw_items = nested.raw_items
            elif hasattr(nested, 'new_items') and nested.new_items:
                raw_items = nested.new_items
        elif hasattr(output, '__iter__') and not isinstance(output, str):
            try:
                raw_items = list(output)
            except Exception:
                pass
        
        captured_count = 0
        
        # Process raw_items if found
        if raw_items:
            for item in raw_items:
                item_type = getattr(item, 'type', None)
                
                # Case 1: Direct internal tool type
                if item_type in internal_tool_types:
                    tool_name = internal_tool_types[item_type]
                    tool_details = self._parse_internal_tool_details(item, item_type)
                    self._add_internal_tool_message(agent_name, item, item_type, tool_name, tool_details)
                    captured_count += 1
                
                # Case 2: Wrapped in tool_call_item
                elif item_type == 'tool_call_item':
                    raw_item = getattr(item, 'raw_item', None)
                    if raw_item:
                        actual_type = self._get_attr(raw_item, 'type')
                        if actual_type in internal_tool_types:
                            tool_name = internal_tool_types[actual_type]
                            tool_details = self._parse_internal_tool_details(raw_item, actual_type)
                            self._add_internal_tool_message(agent_name, raw_item, actual_type, tool_name, tool_details)
                            captured_count += 1
                
                # Case 3: Check nested structure
                else:
                    for nested_attr in ['raw_item', 'item', 'data', 'content']:
                        if hasattr(item, nested_attr):
                            nested = getattr(item, nested_attr)
                            if nested:
                                nested_type = self._get_attr(nested, 'type')
                                if nested_type in internal_tool_types:
                                    tool_name = internal_tool_types[nested_type]
                                    tool_details = self._parse_internal_tool_details(nested, nested_type)
                                    self._add_internal_tool_message(agent_name, nested, nested_type, tool_name, tool_details)
                                    captured_count += 1
        
        # Case 4: Check for web_searches array directly on output
        if hasattr(output, 'web_searches') and output.web_searches:
            for ws in output.web_searches:
                ws_type = self._get_attr(ws, 'type')
                if ws_type == 'web_search_call':
                    tool_details = self._parse_internal_tool_details(ws, 'web_search_call')
                    self._add_internal_tool_message(agent_name, ws, 'web_search_call', 'web_search', tool_details)
                    captured_count += 1
        
        # Case 5: Check output.data for nested data
        if hasattr(output, 'data') and output.data:
            data = output.data
            if hasattr(data, 'raw_items') and data.raw_items:
                for item in data.raw_items:
                    item_type = getattr(item, 'type', None)
                    if item_type in internal_tool_types:
                        tool_name = internal_tool_types[item_type]
                        tool_details = self._parse_internal_tool_details(item, item_type)
                        self._add_internal_tool_message(agent_name, item, item_type, tool_name, tool_details)
                        captured_count += 1
        
        if captured_count > 0:
            logger.info(f"Captured {captured_count} internal tool(s)")
    
    def _get_attr(self, obj: Any, attr: str, default: Any = None) -> Any:
        """Get attribute from object or dict safely"""
        if obj is None:
            return default
        if isinstance(obj, dict):
            return obj.get(attr, default)
        return getattr(obj, attr, default)
    
    def _add_internal_tool_message(self, agent_name: str, item: Any, item_type: str, tool_name: str, tool_details: Dict) -> None:
        """Add an internal tool message to the messages list"""
        self._messages.append(Message(
            role="tool",
            content=f"Internal tool: {tool_name}",
            sender=agent_name,
            tool_name=tool_name,
            is_internal_tool=True,
            internal_tool_type=item_type,
            tool_calls=[{
                "name": tool_name,
                "type": item_type,
                "id": self._get_attr(item, 'id'),
                "status": self._get_attr(item, 'status'),
                "arguments": tool_details.get('arguments'),
                "result": tool_details.get('result'),
            }]
        ))
    
    def _serialize_to_dict(self, obj: Any) -> Any:
        """Serialize Pydantic objects or other complex types to JSON-serializable dicts."""
        if obj is None:
            return None
        if isinstance(obj, (str, int, float, bool)):
            return obj
        if isinstance(obj, dict):
            return {k: self._serialize_to_dict(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self._serialize_to_dict(item) for item in obj]
        # Pydantic model
        if hasattr(obj, 'model_dump'):
            return obj.model_dump()
        # Dataclass or other object with __dict__
        if hasattr(obj, '__dict__'):
            return {k: self._serialize_to_dict(v) for k, v in obj.__dict__.items() if not k.startswith('_')}
        # Fallback to string
        return str(obj)
    
    def _parse_internal_tool_details(self, item: Any, item_type: str) -> Dict:
        """Parse specific details for each internal tool type. Supports both objects and dicts."""
        
        if item_type == 'web_search_call':
            action = self._get_attr(item, 'action')
            result = self._get_attr(item, 'result')
            
            # Primary: sources are in action.sources (when include param is used)
            sources = self._get_attr(action, 'sources') if action else None
            
            # Fallback: if sources is None, try result as fallback
            if sources is None and result:
                sources = (
                    self._get_attr(result, 'sources') or 
                    self._get_attr(result, 'results') or
                    self._get_attr(result, 'web_results')
                )
                if sources is None and isinstance(result, list):
                    sources = result
            
            # Serialize sources to JSON-serializable format
            serialized_sources = self._serialize_to_dict(sources) if sources else None
            
            return {
                "arguments": {
                    "query": self._get_attr(action, 'query') if action else None,
                    "sources": serialized_sources,
                },
                "result": self._serialize_to_dict(result)
            }
        
        elif item_type == 'file_search_call':
            return {
                "arguments": {
                    "query": self._get_attr(item, 'query'),
                    "file_ids": self._get_attr(item, 'file_ids'),
                },
                "result": self._get_attr(item, 'results')
            }
        
        elif item_type == 'code_interpreter_call':
            return {
                "arguments": {
                    "code": self._get_attr(item, 'code'),
                    "language": self._get_attr(item, 'language', 'python'),
                },
                "result": self._get_attr(item, 'output')
            }
        
        elif item_type == 'computer_call':
            action = self._get_attr(item, 'action')
            return {
                "arguments": {
                    "action_type": self._get_attr(action, 'type') if action else None,
                },
                "result": self._get_attr(item, 'output')
            }
        
        return {"arguments": None, "result": None}
    
    async def _flush_batch(self):
        """Upload batched records without blocking the event loop.

        The sync client (HTTP + backoff sleeps) runs in a worker thread. The buffer
        is swapped out before the upload, so records appended meanwhile are kept.
        Chunks that failed with a transient error go back to the buffer for the next
        flush; chunks rejected with a 4xx are dropped and logged as lost.
        """
        if not self._batch_buffer:
            return

        records, self._batch_buffer = self._batch_buffer, []
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(None, self.client.upload_records_batch, records)
        except MonkAIRecordDiscardedError:
            # strict-dedup: the server already processed these records, a retry would loop
            logger.exception("Upload reported discarded records")
            return
        except Exception:
            logger.exception(f"Upload of {len(records)} records failed; kept for retry")
            self._requeue(records)
            return

        failures = result.get('failures') or []
        if not failures:
            logger.info(f"Uploaded {result['total_inserted']} records")
            return

        retry: List[ConversationRecord] = []
        lost = 0
        for failure in failures:
            error = failure.get('error', '')
            index = failure.get('chunk_index', 0)
            chunk = records[index * _UPLOAD_CHUNK_SIZE:(index + 1) * _UPLOAD_CHUNK_SIZE]
            hint = ""
            if "unregistered_namespace" in error:
                hint = (
                    f" Register namespace '{self.namespace}' in the MonkAI Hub panel "
                    "(or POST /namespace/register) before sending traces."
                )
            logger.warning(
                f"Upload of chunk {index} failed "
                f"for namespace '{self.namespace}': {error}.{hint}"
            )
            if _PERMANENT_ERROR.match(error):
                lost += len(chunk)
            else:
                retry.extend(chunk)
        if lost:
            logger.warning(f"Uploaded {result['total_inserted']} records; {lost} records lost")
        if retry:
            logger.warning(
                f"Uploaded {result['total_inserted']} records; "
                f"{len(retry)} records kept for retry on the next flush"
            )
            self._requeue(retry)

    def _requeue(self, records: List[ConversationRecord]) -> None:
        """Put failed records back in front of the buffer, keeping at most _MAX_RETRY_RECORDS."""
        self._batch_buffer[:0] = records
        overflow = len(self._batch_buffer) - _MAX_RETRY_RECORDS
        if overflow > 0:
            del self._batch_buffer[:overflow]
            logger.warning(f"Retry buffer full; {overflow} oldest records lost")

    def __del__(self):
        """Warn about records that were never flushed (no I/O at garbage collection)."""
        if getattr(self, '_batch_buffer', None):
            logger.warning(
                f"{len(self._batch_buffer)} buffered records were not uploaded; "
                "call `await hooks.flush()` after your agent run"
            )

    def _capture_internal_tools_from_result(self, result: Any, agent_name: str) -> None:
        """
        Capture internal tools from the complete RunResult object.
        Called AFTER Runner.run() returns, when we have access to new_items and raw_responses.
        
        This is the CORRECT place to capture internal tools because:
        - on_agent_end only receives final_output (a string), not the full RunResult
        - RunResult.new_items contains all ToolCallItem objects with web_search_call, etc.
        """
        
        internal_tool_types = {
            'web_search_call': 'web_search',
            'file_search_call': 'file_search',
            'code_interpreter_call': 'code_interpreter',
            'computer_call': 'computer_use',
        }
        
        captured_count = 0
        
        # Check for new_items (primary source)
        new_items = getattr(result, 'new_items', None)
        if new_items:
            captured_count += self._process_items_for_internal_tools(new_items, agent_name, 'result.new_items', internal_tool_types)
        
        # Also check raw_responses as backup
        raw_responses = getattr(result, 'raw_responses', None)
        if raw_responses:
            for i, resp in enumerate(raw_responses):
                resp_output = getattr(resp, 'output', None)
                if resp_output and isinstance(resp_output, list):
                    captured_count += self._process_items_for_internal_tools(resp_output, agent_name, f'result.raw_responses[{i}].output', internal_tool_types)
        
        if captured_count > 0:
            # Add internal tools to the LAST buffered record (the one from on_agent_end)
            if self._batch_buffer:
                last_record = self._batch_buffer[-1]
                internal_tool_messages = [m for m in self._messages if getattr(m, 'is_internal_tool', False)]
                if internal_tool_messages:
                    existing_msgs = last_record.msg if isinstance(last_record.msg, list) else []
                    last_record.msg = existing_msgs + internal_tool_messages
    
    def _process_items_for_internal_tools(self, items: list, agent_name: str, source: str, internal_tool_types: dict) -> int:
        """Process a list of items to extract internal tools. Returns count of captured tools."""
        captured_count = 0
        
        for item in items:
            item_type = self._get_attr(item, 'type')
            
            # Case 1: Direct internal tool (item.type == 'web_search_call')
            if item_type in internal_tool_types:
                tool_name = internal_tool_types[item_type]
                tool_details = self._parse_internal_tool_details(item, item_type)
                self._add_internal_tool_message(agent_name, item, item_type, tool_name, tool_details)
                captured_count += 1
                continue
            
            # Case 2: Wrapped in ToolCallItem (item.type == 'tool_call_item')
            if item_type == 'tool_call_item':
                raw_item = self._get_attr(item, 'raw_item')
                if raw_item:
                    actual_type = self._get_attr(raw_item, 'type')
                    if actual_type in internal_tool_types:
                        tool_name = internal_tool_types[actual_type]
                        tool_details = self._parse_internal_tool_details(raw_item, actual_type)
                        self._add_internal_tool_message(agent_name, raw_item, actual_type, tool_name, tool_details)
                        captured_count += 1
        
        return captured_count
    
    @staticmethod
    async def run_with_tracking(agent: Agent, user_input: str, hooks: 'MonkAIRunHooks', **kwargs):
        """
        Convenience wrapper for Runner.run() that automatically captures user input
        and internal tools from the complete RunResult.
        
        This is the recommended way to use MonkAIRunHooks.
        
        BREAKING CHANGE in v0.2.4: This method is now async and must be awaited.
        
        v0.2.7: Fixed include params - now passed via RunConfig.model_settings.response_include
        instead of as a direct kwarg (which was being ignored by Runner.run).
        
        Usage:
            hooks = MonkAIRunHooks(...)
            result = await MonkAIRunHooks.run_with_tracking(agent, "Hello", hooks)
        """
        # Set user input before running
        hooks.set_user_input(user_input)
        
        # Skip auto-flush in on_agent_end - we'll flush after capturing internal tools
        hooks._skip_auto_flush = True
        
        # Import Runner and RunConfig here to avoid circular dependency
        from agents import Runner
        
        # Get or create RunConfig with model_settings that include response_include
        run_config = kwargs.pop('run_config', None)
        
        # Required includes for capturing internal tool sources
        required_includes = [
            "web_search_call.action.sources",
            "file_search_call.results",
        ]
        
        result = None
        try:
            # Try to use RunConfig with ModelSettings (agents SDK >= 0.1.0)
            from agents import RunConfig, ModelSettings
            
            if run_config is None:
                run_config = RunConfig(
                    model_settings=ModelSettings(
                        response_include=required_includes
                    )
                )
            else:
                existing_settings = run_config.model_settings
                if existing_settings is None:
                    run_config.model_settings = ModelSettings(
                        response_include=required_includes
                    )
                else:
                    existing_includes = existing_settings.response_include or []
                    merged_includes = list(existing_includes)
                    for inc in required_includes:
                        if inc not in merged_includes:
                            merged_includes.append(inc)
                    existing_settings.response_include = merged_includes
            
            result = await Runner.run(agent, user_input, hooks=hooks, run_config=run_config, **kwargs)
            
            # Capture internal tools BEFORE flush (while buffer still has records)
            if result:
                hooks._capture_internal_tools_from_result(result, agent.name)
            
        except ImportError:
            # Fallback for older agents SDK versions without RunConfig/ModelSettings
            logger.warning("agents SDK doesn't support RunConfig/ModelSettings, sources may be null")
            result = await Runner.run(agent, user_input, hooks=hooks, **kwargs)
            
            # Capture internal tools in fallback path too
            if result:
                hooks._capture_internal_tools_from_result(result, agent.name)
        
        except Exception as e:
            logger.error(f"Error in run_with_tracking: {e}")
            raise
        
        finally:
            # Reset skip flag
            hooks._skip_auto_flush = False
            
            # ALWAYS flush records AFTER capturing internal tools
            if hooks._batch_buffer:
                try:
                    await hooks._flush_batch()
                except Exception as flush_error:
                    logger.error(f"Flush error: {flush_error}")
        
        return result
    
    async def flush(self) -> None:
        """
        Force flush all buffered records immediately.
        Call this after your agent run if using Runner.run() directly.
        
        Usage:
            result = await Runner.run(agent, input, hooks=hooks)
            await hooks.flush()  # Ensure records are uploaded
        """
        await self._flush_batch()

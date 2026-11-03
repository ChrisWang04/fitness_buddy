import asyncio
import inspect
import json

from core.logging_config import get_logger, setup_logging

# Setup logging configuration
setup_logging()
import time
import warnings
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from langchain_core._api import LangChainBetaWarning
from langchain_core.messages import AIMessage, AIMessageChunk, AnyMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langfuse import Langfuse  # type: ignore[import-untyped]
from langfuse.callback import CallbackHandler  # type: ignore[import-untyped]
from langgraph.types import Command, Interrupt
from langsmith import Client as LangsmithClient
from starlette.middleware.base import BaseHTTPMiddleware

from agents import DEFAULT_AGENT, AgentGraph, get_agent, get_all_agent_info
# TODO: import your agent initialization
# TODO: import your section templates
from core import settings
from core.settings import DatabaseType
# Removed: # DentApp (removed) integration
from memory import initialize_database, initialize_store, pg_manager
from schema import (
    ChatHistory,
    ChatHistoryInput,
    ChatMessage,
    Feedback,
    FeedbackResponse,
    InvokeResponse,
    RefineSectionInput,
    SaveBusinessPlanInput,
    SaveSectionInput,
    ServiceMetadata,
    StreamInput,
    UserInput,
)
from service.utils import (
    convert_message_content_to_string,
    langchain_to_chat_message,
    remove_tool_calls,
)

warnings.filterwarnings("ignore", category=LangChainBetaWarning)
logger = get_logger(__name__)


# Strong references to graph runs that outlived their SSE connection. Without a
# reference the event loop can garbage-collect a still-pending task ("Task was
# destroyed but it is pending!"), killing the run.
_detached_runs: set[asyncio.Task] = set()


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Middleware to log all incoming frontend requests with detailed information."""
    
    async def dispatch(self, request: Request, call_next):
        # Generate unique request ID for tracking
        request_id = str(uuid4())[:8]
        start_time = time.time()
        
        # Log request details
        logger.info(f"=== FRONTEND_REQUEST_START: {request_id} ===")
        logger.info(f"FRONTEND_REQUEST: {request.method} {request.url}")
        logger.info(f"FRONTEND_REQUEST: Client IP: {request.client.host if request.client else 'unknown'}")
        logger.info(f"FRONTEND_REQUEST: User-Agent: {request.headers.get('user-agent', 'unknown')}")
        logger.info(f"FRONTEND_REQUEST: Content-Type: {request.headers.get('content-type', 'unknown')}")
        
        # Log all headers (excluding sensitive ones)
        sensitive_headers = {'authorization', 'cookie', 'x-api-key'}
        headers_to_log = {
            k: v for k, v in request.headers.items() 
            if k.lower() not in sensitive_headers
        }
        logger.info(f"FRONTEND_REQUEST: Headers: {headers_to_log}")
        
        # Log query parameters
        if request.query_params:
            logger.info(f"FRONTEND_REQUEST: Query params: {dict(request.query_params)}")
        
        # Log request body for POST/PUT requests, but skip for streaming endpoints
        is_streaming_endpoint = "/stream" in str(request.url.path)
        if request.method in ["POST", "PUT", "PATCH"] and not is_streaming_endpoint:
            try:
                # Use the safer approach for non-streaming endpoints
                body = await request.body()
                if body:
                    # Try to parse as JSON for better logging
                    try:
                        body_json = json.loads(body.decode('utf-8'))
                        # Mask sensitive fields
                        masked_body = mask_sensitive_fields(body_json)
                        logger.info(f"FRONTEND_REQUEST: Body (JSON): {json.dumps(masked_body, ensure_ascii=False)}")
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        # Log as raw text if not JSON
                        body_str = body.decode('utf-8', errors='replace')[:1000]  # Limit size
                        logger.info(f"FRONTEND_REQUEST: Body (raw): {body_str}")
                else:
                    logger.info("FRONTEND_REQUEST: Body: (empty)")
                    
            except Exception as e:
                logger.warning(f"FRONTEND_REQUEST: Could not read body: {e}")
        elif is_streaming_endpoint:
            # For streaming endpoints, just log that we're skipping body logging
            logger.info("FRONTEND_REQUEST: Body: (skipped for streaming endpoint)")
        
        # Process the request
        try:
            response = await call_next(request)
            process_time = time.time() - start_time
            
            # Log response details
            logger.info(f"=== FRONTEND_RESPONSE_END: {request_id} ===")
            logger.info(f"FRONTEND_RESPONSE: Status: {response.status_code}")
            logger.info(f"FRONTEND_RESPONSE: Processing time: {process_time:.3f}s")
            logger.info(f"FRONTEND_RESPONSE: Content-Type: {response.headers.get('content-type', 'unknown')}")
            
            return response
            
        except Exception as e:
            process_time = time.time() - start_time
            logger.error(f"=== FRONTEND_REQUEST_ERROR: {request_id} ===")
            logger.error(f"FRONTEND_ERROR: {str(e)}")
            logger.error(f"FRONTEND_ERROR: Processing time: {process_time:.3f}s")
            raise


def mask_sensitive_fields(data: dict | list | Any) -> dict | list | Any:
    """Mask sensitive fields in request data for logging."""
    if isinstance(data, dict):
        masked = {}
        for key, value in data.items():
            key_lower = key.lower()
            if any(sensitive in key_lower for sensitive in ['password', 'token', 'secret', 'key', 'auth']):
                masked[key] = "***MASKED***"
            elif isinstance(value, (dict, list)):
                masked[key] = mask_sensitive_fields(value)
            else:
                masked[key] = value
        return masked
    elif isinstance(data, list):
        return [mask_sensitive_fields(item) for item in data]
    else:
        return data


def verify_bearer(
    http_auth: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(HTTPBearer(description="Please provide AUTH_SECRET api key.", auto_error=False)),
    ],
) -> None:
    if not settings.AUTH_SECRET:
        return
    auth_secret = settings.AUTH_SECRET.get_secret_value()
    if not http_auth or http_auth.credentials != auth_secret:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Configurable lifespan that initializes the appropriate database checkpointer and store
    based on settings.
    """
    # Initialize Realtime worker if enabled
    realtime_worker = None
    if settings.USE_SUPABASE_REALTIME:
        try:
            from integrations.supabase.realtime_worker import RealtimeWorker
            realtime_worker = RealtimeWorker()
            await realtime_worker.start()
            app.state.realtime_worker = realtime_worker
            logger.info("✅ Realtime worker started")
        except Exception as e:
            logger.error(f"Failed to start Realtime worker: {e}", exc_info=True)
            # Continue without Realtime worker
    
    try:
        if settings.DATABASE_TYPE == DatabaseType.POSTGRES:
            # Initialize PostgreSQL connection pool
            await pg_manager.setup()
            saver = pg_manager.get_saver()
            store = pg_manager.get_store()
            
            # Configure all agents
            agents = get_all_agent_info()
            for a in agents:
                agent = get_agent(a.key)
                agent.checkpointer = saver
                agent.store = store
            
            logger.info("Application startup complete with PostgreSQL connection pool")
            yield
            
            # Clean up connection pool
            await pg_manager.cleanup()
        else:
            # SQLite or MongoDB - use original logic
            async with initialize_database() as saver, initialize_store() as store:
                # Set up both components
                if hasattr(saver, "setup"):  # ignore: union-attr
                    await saver.setup()
                # Only setup store for Postgres as InMemoryStore doesn't need setup
                if hasattr(store, "setup"):  # ignore: union-attr
                    await store.setup()

                # Configure agents with both memory components
                agents = get_all_agent_info()
                for a in agents:
                    agent = get_agent(a.key)
                    # Set checkpointer for thread-scoped memory (conversation history)
                    agent.checkpointer = saver
                    # Set store for long-term memory (cross-conversation knowledge)
                    agent.store = store
                yield
    except Exception as e:
        logger.error(f"Error during database/store initialization: {e}")
        raise
    finally:
        # Stop Realtime worker on shutdown
        if realtime_worker:
            await realtime_worker.stop()
            logger.info("✅ Realtime worker stopped")


app = FastAPI(lifespan=lifespan)

# Add CORS middleware to allow frontend requests
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # In production, replace with specific origins like ["https://fitnessbuddy-chris.vercel.app"]
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add request logging middleware
app.add_middleware(RequestLoggingMiddleware)

router = APIRouter(dependencies=[Depends(verify_bearer)])


@router.get("/info")
async def info() -> ServiceMetadata:
    from schema import EndpointInfo

    return ServiceMetadata(
        agents=get_all_agent_info(),
        models=[],  # Models are server-managed, not user-selectable
        default_agent=DEFAULT_AGENT,
        default_model=None,  # Model selection is server-internal
        endpoints=[
            EndpointInfo(
                path="/sections/{agent_id}",
                method="GET",
                description="List every section of a conversation, in order, with its status.",
                parameters={"user_id": "User identifier (query)", "thread_id": "Conversation identifier (query)"},
                example="/sections/fitness_buddy?user_id=12&thread_id=<thread_id>",
            ),
            EndpointInfo(
                path="/sections/{agent_id}/{section_id}",
                method="GET",
                description="One section's saved content as plain text, or section=null if nothing is saved yet.",
                parameters={
                    "section_id": "goals, profile, schedule, preferences or nutrition",
                    "user_id": "User identifier (query)",
                    "thread_id": "Conversation identifier (query)",
                },
                example="/sections/fitness_buddy/goals?user_id=12&thread_id=<thread_id>",
            ),
            EndpointInfo(
                path="/sections/{agent_id}/{section_id}/refine",
                method="POST",
                description="Suggest an AI rewrite of one section following an instruction. Returns the suggestion only; nothing is saved.",
                parameters={
                    "body.user_id": "User identifier",
                    "body.thread_id": "Conversation identifier",
                    "body.refinement_prompt": "How to rewrite it, e.g. 'Make it more concise'",
                },
                example='{"user_id": 12, "thread_id": "<thread_id>", "refinement_prompt": "Make it more concise"}',
            ),
            EndpointInfo(
                path="/sections/{agent_id}/{section_id}",
                method="PUT",
                description="Save edited content for one section, to both the database row and the conversation's checkpointed state (which the plan is built from).",
                parameters={"body.user_id": "User identifier", "body.thread_id": "Conversation identifier", "body.text": "New plain-text content"},
                example='{"user_id": 12, "thread_id": "<thread_id>", "text": "..."}',
            ),
            EndpointInfo(
                path="/business_plan/{agent_id}",
                method="GET / POST",
                description="GET reads a conversation's saved final plan (markdown); POST saves an edited one. No regeneration.",
                parameters={"user_id": "User identifier", "thread_id": "Conversation identifier", "body.markdown": "POST only: the edited plan"},
                example="/business_plan/fitness_buddy?user_id=12&thread_id=<thread_id>",
            ),
        ]
    )


def _get_agent_or_404(agent_id: str) -> AgentGraph:
    """Look up an agent, treating an unknown id as a client error.

    get_agent is a plain dict lookup, so an unknown id used to escape as a KeyError
    and come back as a 500.
    """
    try:
        return get_agent(agent_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Unknown agent: {agent_id}")


async def _handle_input(user_input: UserInput, agent: AgentGraph, agent_id: str) -> tuple[dict[str, Any], UUID]:
    """
    Parse user input and handle any required interrupt resumption.
    Returns kwargs for agent invocation and the run_id.
    """
    run_id = uuid4()
    thread_id = user_input.thread_id
    user_id = user_input.user_id

    callbacks = []
    if settings.LANGFUSE_TRACING:
        langfuse_handler = CallbackHandler()
        callbacks.append(langfuse_handler)

    initial_state = None
    if not thread_id:
        # New conversation: mint a thread_id for LangGraph's checkpointer.
        # State bootstrapping (section_states, current_section, identity) is
        # handled by the graph's initialize_node from config on cold start.
        if agent_id != "fitness_buddy":
            raise ValueError(f"Unknown agent: {agent_id}")

        thread_id = str(uuid4())
        logger.info(f"Initialized new thread with ID: {thread_id}")
    else:
        # This is an existing conversation, so we load the state
        logger.info(f"Loading existing thread with ID: {thread_id}")
    
    # Build the configurable dict
    configurable = {
        "thread_id": thread_id,
        "user_id": user_id,
    }
    
    # Pass thread_id to agent
    configurable["thread_id"] = thread_id
    
    # Add user's custom agent config if provided
    if user_input.agent_config:
        if overlap := configurable.keys() & user_input.agent_config.keys():
            raise HTTPException(
                status_code=422,
                detail=f"agent_config contains reserved keys: {overlap}",
            )
        configurable.update(user_input.agent_config)
    
    # Create a configuration for the thread
    config = RunnableConfig(
        configurable=configurable,
        run_id=run_id,
        callbacks=callbacks,
    )

    # Check for interrupts that need to be resumed
    # Extract current section for HumanMessage metadata
    current_section = None
    if not user_input.thread_id:
        # New thread - freshly initialized state, no interrupts to resume
        # Avoid calling aget_state which might trigger unexpected graph execution
        interrupted_tasks = []
        # Get current_section from initial_state that was just created
        if initial_state:
            if hasattr(initial_state, 'current_section'):
                current_section = initial_state.current_section
            else:
                current_section = initial_state.get("current_section")
    else:
        # Existing thread - check if there are interrupts to resume
        state = await agent.aget_state(config=config)
        interrupted_tasks = [
            task for task in state.tasks if hasattr(task, "interrupts") and task.interrupts
        ]
        # Extract current section from state for HumanMessage metadata
        current_section = state.values.get("current_section") if state.values else None

    input: Command | dict[str, Any]
    if interrupted_tasks:
        input = Command(resume=user_input.message)
    else:
        # Create HumanMessage with section metadata in additional_kwargs
        additional_kwargs = {}
        if current_section:
            # Get the section string ID (e.g., "interview", "icp", "pain")
            section_id_str = current_section.value if hasattr(current_section, 'value') else str(current_section)
            additional_kwargs.update({
                "section_id": section_id_str,
                "agent_name": agent_id,
            })

        input = {"messages": [HumanMessage(content=user_input.message, additional_kwargs=additional_kwargs)]}

    kwargs = {
        "input": input,
        "config": config,
    }

    return kwargs, run_id


@router.post("/{agent_id}/invoke")
@router.post("/invoke")
async def invoke(user_input: UserInput, agent_id: str = DEFAULT_AGENT) -> InvokeResponse:
    """
    Invoke an agent with user input to retrieve a final response.

    If agent_id is not provided, the default agent will be used.
    Use thread_id to persist and continue a multi-turn conversation. run_id kwarg
    is also attached to messages for recording feedback.
    Use user_id to persist and continue a conversation across multiple threads.
    """
    # Log detailed invoke request
    logger.info(f"=== INVOKE_REQUEST: agent_id={agent_id} ===")
    logger.info(f"INVOKE_REQUEST: user_id={user_input.user_id}")
    logger.info(f"INVOKE_REQUEST: thread_id={user_input.thread_id}")
    # Model selection is handled by server configuration
    logger.info(f"INVOKE_REQUEST: message_length={len(user_input.message) if user_input.message else 0}")
    logger.info(f"INVOKE_REQUEST: agent_config={user_input.agent_config}")
    
    # NOTE: Currently this only returns the last message or interrupt.
    # In the case of an agent outputting multiple AIMessages (such as the background step
    # in interrupt-agent, or a tool step in research-assistant), it's omitted. Arguably,
    # you'd want to include it. You could update the API to return a list of ChatMessages
    # in that case.
    
    agent: AgentGraph = _get_agent_or_404(agent_id)
    kwargs, run_id = await _handle_input(user_input, agent, agent_id)
    
    logger.info(f"INVOKE_REQUEST: run_id={run_id}")
    logger.info(f"INVOKE_REQUEST: config_thread_id={kwargs['config']['configurable']['thread_id']}")
    
    # Subscribe to Realtime for this thread if enabled
    if settings.USE_SUPABASE_REALTIME:
        try:
            realtime_worker = app.state.realtime_worker
            thread_id = kwargs['config']['configurable']['thread_id']
            user_id = user_input.user_id or 1
            await realtime_worker.subscribe_to_thread(
                user_id=user_id,
                thread_id=thread_id,
                agent_id=agent_id
            )
        except AttributeError:
            # Realtime worker not initialized
            pass
        except Exception as e:
            logger.warning(f"Failed to subscribe to Realtime for thread {thread_id}: {e}")

    try:
        response_events: list[tuple[str, Any]] = await agent.ainvoke(**kwargs, stream_mode=["updates", "values"])  # type: ignore # fmt: skip
        response_type, response = response_events[-1]
        if response_type == "values":
            # Normal response, the agent completed successfully
            output = langchain_to_chat_message(response["messages"][-1])
        elif response_type == "updates" and "__interrupt__" in response:
            # The last thing to occur was an interrupt
            # Return the value of the first interrupt as an AIMessage
            output = langchain_to_chat_message(
                AIMessage(content=response["__interrupt__"][0].value)
            )
        else:
            raise ValueError(f"Unexpected response type: {response_type}")

        output.run_id = str(run_id)

        # Get the latest state to include section data
        state = await agent.aget_state(config=kwargs["config"])
        if "current_section" in state.values:
            from agents.fitness_buddy.enums import SectionID

            # Read back from the checkpoint, so it may be a plain str rather than the
            # enum (the Postgres saver stores str-valued channels inline as JSON).
            current_section_enum = SectionID(state.values["current_section"])
            current_section_id = current_section_enum.value
            section_state = state.values.get("section_states", {}).get(current_section_id)
            # Resolve the section template from the agent's own registry.
            # fitness_buddy has no section->DB-id mapping, so database_id stays None.
            if agent_id != "fitness_buddy":
                raise ValueError(f"Unknown agent: {agent_id}")

            from agents.fitness_buddy.prompts import get_section_template

            try:
                section_template = get_section_template(current_section_enum)
            except (ValueError, TypeError):
                section_template = None

            section_data = {
                "database_id": None,
                "name": section_template.name if section_template else "Unknown Section",
                "status": section_state.status.value if section_state else "pending",
            }
            output.custom_data["section"] = section_data

        invoke_response = InvokeResponse(
            output=output,
            thread_id=kwargs["config"]["configurable"]["thread_id"],
            user_id=kwargs["config"]["configurable"]["user_id"],
        )
        
        # Log successful response
        logger.info(f"=== INVOKE_RESPONSE_SUCCESS: run_id={run_id} ===")
        logger.info(f"INVOKE_RESPONSE: output_type={output.type}")
        logger.info(f"INVOKE_RESPONSE: content_length={len(output.content) if output.content else 0}")
        logger.info(f"INVOKE_RESPONSE: thread_id={invoke_response.thread_id}")
        logger.info(f"INVOKE_RESPONSE: user_id={invoke_response.user_id}")
        logger.info(f"INVOKE_RESPONSE: has_custom_data={bool(output.custom_data)}")
        
        return invoke_response
    except Exception as e:
        logger.error(f"=== INVOKE_ERROR: run_id={run_id} ===")
        logger.error(f"INVOKE_ERROR: {str(e)}")
        logger.error(f"INVOKE_ERROR: agent_id={agent_id}")
        logger.error(f"INVOKE_ERROR: user_id={user_input.user_id}")
        logger.error(f"INVOKE_ERROR: thread_id={user_input.thread_id}")
        raise HTTPException(status_code=500, detail="Unexpected error")


async def message_generator(
    user_input: StreamInput, agent_id: str = DEFAULT_AGENT, request: Request | None = None
) -> AsyncGenerator[str, None]:
    """
    Generate a stream of messages from the agent.

    This is the workhorse method for the /stream endpoint.
    """
    # Log stream request summary
    thread_id_display = user_input.thread_id if user_input.thread_id else 'new'
    logger.info(f"[STREAM] Start: agent={agent_id}, user={user_input.user_id}, thread_id={thread_id_display}")
    
    agent: AgentGraph = get_agent(agent_id)
    kwargs, run_id = await _handle_input(user_input, agent, agent_id)
    
    logger.debug(f"Stream run_id: {run_id}")
    
    # Subscribe to Realtime for this thread if enabled
    if settings.USE_SUPABASE_REALTIME and request and hasattr(request.app.state, 'realtime_worker'):
        realtime_worker = request.app.state.realtime_worker
        thread_id = kwargs['config']['configurable']['thread_id']
        user_id = user_input.user_id or 1
        try:
            await realtime_worker.subscribe_to_thread(
                user_id=user_id,
                thread_id=thread_id,
                agent_id=agent_id
            )
        except Exception as e:
            logger.warning(f"Failed to subscribe to Realtime for thread {thread_id}: {e}")

    # Get the current thread's message history length to filter out historical messages
    try:
        current_state = await agent.aget_state(config=kwargs["config"])
        initial_message_count = len(current_state.values.get("messages", []))
        logger.debug(f"Initial message count: {initial_message_count}")
    except Exception as e:
        logger.debug(f"Could not get initial message count: {e}")
        initial_message_count = 0

    sent_message_count = 0  # Track the number of messages sent to prevent duplicates
    # Id of the AI message whose tokens we're currently streaming. When a section
    # advances, one turn produces two replies (the acknowledgement, then the next
    # section's opener); without a break they arrive glued together ("...got it!Now").
    streaming_msg_id: str | None = None

    # Long-running, non-streaming nodes (e.g. the final-plan generation, which is
    # tagged skip_stream and can take 60-90s) emit no chunks while they run. Left
    # as a plain `async for` over agent.astream(...), the connection goes fully
    # silent for that whole window — long enough for the client's own idle-stream
    # timeout to kill the connection before the plan ever arrives.
    #
    # Wrapping the `async for` loop itself in asyncio.wait_for() does NOT work
    # here: LangGraph's astream() doesn't respond to task cancellation the way
    # wait_for expects, so the timeout silently never fires (confirmed via local
    # testing — an independent ticker task proved the event loop stayed free the
    # whole time, yet wait_for(..., timeout=15) never raised even once over 80+
    # seconds). Instead, consume astream() in its own background task that pushes
    # every event onto a queue, and poll that queue with a timeout — the queue's
    # own get() correctly honors asyncio timeouts regardless of the producer.
    _event_queue: asyncio.Queue = asyncio.Queue()
    _STREAM_DONE = object()

    async def _pump_stream_events():
        try:
            async for ev in agent.astream(**kwargs, stream_mode=["updates", "messages", "custom"]):
                await _event_queue.put(ev)
        except Exception as exc:  # noqa: BLE001 — forward to the consumer, don't swallow
            await _event_queue.put(exc)
        finally:
            await _event_queue.put(_STREAM_DONE)

    _pump_task = asyncio.create_task(_pump_stream_events())

    try:
        # Send metadata as the first event in the stream
        thread_id = kwargs["config"]["configurable"]["thread_id"]
        user_id = kwargs["config"]["configurable"]["user_id"]

        yield f"data: {json.dumps({'type': 'metadata', 'content': {'thread_id': thread_id, 'user_id': user_id, 'run_id': str(run_id)}})}\n\n"

        # Process streamed events from the graph and yield messages over the SSE stream.
        #
        # A fixed per-item timeout on _event_queue.get() is NOT enough: large
        # max_tokens calls (e.g. implementation_node's plan generation) make the
        # Anthropic SDK stream internally even though the node calls .ainvoke(),
        # so LangGraph's astream() keeps emitting "messages" chunks the whole
        # time — the queue never goes idle. Those chunks are correctly filtered
        # out below (tagged skip_stream, so the raw plan text doesn't leak into
        # the chat bubble), so none of them ever produce a real yield to the
        # client, and the connection still looks idle from the client's side.
        # Track time since the last REAL client-facing yield instead, and use a
        # shrinking timeout so a heartbeat fires the moment that deadline is hit
        # regardless of how many filtered-out items pass through in between.
        last_yield_at = time.monotonic()
        HEARTBEAT_SECONDS = 15
        while True:
            remaining = HEARTBEAT_SECONDS - (time.monotonic() - last_yield_at)
            if remaining <= 0:
                yield ": heartbeat\n\n"
                last_yield_at = time.monotonic()
                continue
            try:
                stream_event = await asyncio.wait_for(_event_queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                yield ": heartbeat\n\n"
                last_yield_at = time.monotonic()
                continue
            if stream_event is _STREAM_DONE:
                break
            if isinstance(stream_event, Exception):
                raise stream_event

            # Log stream events efficiently
            if isinstance(stream_event, tuple):
                stream_mode, _ = stream_event
                logger.stream_event("received", {"mode": stream_mode})
            else:
                logger.stream_event("received", {"mode": "unknown"})

            if not isinstance(stream_event, tuple):
                continue
            stream_mode, event = stream_event
            new_messages = []
            if stream_mode == "updates":
                for node, updates in event.items():
                    # A simple approach to handle agent interrupts.
                    # In a more sophisticated implementation, we could add
                    # some structured ChatMessage type to return the interrupt value.
                    if node == "__interrupt__":
                        interrupt: Interrupt
                        for interrupt in updates:
                            new_messages.append(AIMessage(content=interrupt.value))
                        continue
                    updates = updates or {}
                    
                    # STREAM_FIX: Only send NEW messages (not historical ones)
                    # Use initial_message_count to filter out messages that were already in the thread
                    update_messages = updates.get("messages", [])
                    
                    # Only add messages that are new (beyond the initial count)
                    if len(update_messages) > 0:
                        # If we have an initial count, only take messages after that position
                        if initial_message_count > 0 and len(update_messages) > initial_message_count:
                            new_messages.extend(update_messages[initial_message_count:])
                            logger.debug(f"Sending {len(update_messages[initial_message_count:])} new messages")
                        # If no initial count or this is the first batch, check against sent_message_count
                        elif len(update_messages) > sent_message_count:
                            new_messages.extend(update_messages[sent_message_count:])
                            sent_message_count = len(update_messages)
                            logger.debug(f"Sending {len(new_messages)} new messages")

            if stream_mode == "custom":
                # Plan chunks stream out as their own SSE event so the frontend can
                # append them into the standalone plan card. Handled here (and NOT
                # passed into the message pipeline below) so they never land in the
                # chat bubble as ordinary message content.
                if isinstance(event, dict) and event.get("type") == "final_plan_chunk":
                    yield f"data: {json.dumps({'type': 'final_plan_chunk', 'content': event.get('content', '')})}\n\n"
                    last_yield_at = time.monotonic()
                    continue
                new_messages = [event]

            # LangGraph streaming may emit tuples: (field_name, field_value)
            # e.g. ('content', <str>), ('tool_calls', [ToolCall,...]), ('additional_kwargs', {...}), etc.
            # We accumulate only supported fields into `parts` and skip unsupported metadata.
            # More info at: https://langchain-ai.github.io/langgraph/cloud/how-tos/stream_messages/
            processed_messages = []
            current_message: dict[str, Any] = {}
            for message in new_messages:
                if isinstance(message, tuple):
                    key, value = message
                    # Skip function calling related tuples - these are internal operations, not user messages
                    if key in ['tool_calls', 'additional_kwargs', 'invalid_tool_calls']:
                        logger.debug(f"Skipping function call tuple: {key}")
                        continue
                    # Store parts in temporary dict
                    logger.debug(f"Processing tuple: {key}")
                    current_message[key] = value
                else:
                    # Add complete message if we have one in progress
                    if current_message:
                        # Only process messages that contain content (user-facing messages)
                        if 'content' in current_message:
                            processed_messages.append(_create_ai_message(current_message))
                        current_message = {}
                    processed_messages.append(message)

            # Add any remaining message parts
            if current_message:
                # Only process messages that contain content (user-facing messages)
                if 'content' in current_message:
                    processed_messages.append(_create_ai_message(current_message))

            for message in processed_messages:
                try:
                    # FIX: Skip processing for internal, content-less messages from structured_output calls
                    if isinstance(message, AIMessage) and not message.content:
                        if message.tool_calls or message.invalid_tool_calls:
                            logger.debug("Skipping internal tool_call message")
                            continue
                    
                    logger.debug(f"CONVERTING message type: {type(message).__name__}")
                    chat_message = langchain_to_chat_message(message)
                    logger.debug(f"CONVERSION SUCCESS for {type(message).__name__}")
                    chat_message.run_id = str(run_id)
                except Exception as e:
                    logger.error(f"❌ CONVERSION FAILED: {e}")
                    logger.error(f"❌ FAILED MESSAGE TYPE: {type(message).__name__}")
                    logger.error(f"❌ FAILED MESSAGE CONTENT: {repr(message)}")
                    yield f"data: {json.dumps({'type': 'error', 'content': 'Unexpected error'})}\n\n"
                    last_yield_at = time.monotonic()
                    continue
                # LangGraph re-sends the input message, which feels weird, so drop it
                if chat_message.type == "human" and chat_message.content == user_input.message:
                    continue
                yield f"data: {json.dumps({'type': 'message', 'content': chat_message.model_dump()})}\n\n"
                last_yield_at = time.monotonic()

            if stream_mode == "messages":
                if not user_input.stream_tokens:
                    continue
                msg, metadata = event
                # Skip messages with internal tags
                tags = metadata.get("tags", [])
                if any(tag in tags for tag in ["skip_stream", "internal_extraction", "do_not_stream", "internal_decision"]):
                    logger.debug(f"Skipping message with internal tags: {tags}")
                    continue
                # Only process AIMessageChunk for token streaming
                if not isinstance(msg, AIMessageChunk):
                    continue
                content = remove_tool_calls(msg.content)
                if content:
                    # Empty content in the context of OpenAI usually means
                    # that the model is asking for a tool to be invoked.
                    # So we only print non-empty content.
                    if streaming_msg_id is not None and msg.id != streaming_msg_id:
                        yield f"data: {json.dumps({'type': 'token', 'content': chr(10) * 2})}\n\n"
                    streaming_msg_id = msg.id
                    yield f"data: {json.dumps({'type': 'token', 'content': convert_message_content_to_string(content)})}\n\n"
                    last_yield_at = time.monotonic()
    except Exception as e:
        import traceback
        logger.error(f"[STREAM ERROR] {str(e)} (run_id={run_id}, agent={agent_id})")
        logger.error(f"[STREAM ERROR TRACEBACK]\n{traceback.format_exc()}")
        yield f"data: {json.dumps({'type': 'error', 'content': 'Internal server error'})}\n\n"
    finally:
        # Deliberately do NOT cancel the graph here.
        #
        # On Vercel Hobby the /api/chat function is killed at 60s while plan
        # generation needs ~80s, so this finally runs *mid-generation* on a
        # disconnect. Cancelling took the whole graph down with it: the plan was
        # never finished and never persisted (observed as "Task was destroyed but
        # it is pending!" from langgraph's internal queue), leaving the card stuck
        # with only the chunks that had already streamed and nothing in the
        # database for the recovery poll to find. Letting the run finish in the
        # background is the entire premise of that fallback.
        if _pump_task.done():
            _pump_task_exc = _pump_task.exception() if not _pump_task.cancelled() else None
            if _pump_task_exc:
                logger.error(f"[STREAM] graph run failed: {_pump_task_exc}")
        else:
            _detached_runs.add(_pump_task)
            _pump_task.add_done_callback(_detached_runs.discard)
            logger.info("[STREAM] client gone; letting the graph finish and persist in background")
        # Fetch the final graph state once, then emit section data and (if the
        # conversation finished) the final plan as INDEPENDENT guarded blocks, so a
        # failure serializing one never suppresses the other.
        final_state = None
        try:
            final_state = await agent.aget_state(config=kwargs["config"])
        except Exception as e:
            logger.error(f"Error getting final state: {e}")

        if final_state is not None:
            # Section data
            try:
                if "current_section" in final_state.values:
                    from agents.fitness_buddy.enums import SectionID

                    # Read back from the checkpoint, so it may be a plain str rather
                    # than the enum (the Postgres saver stores str-valued channels
                    # inline as JSON).
                    current_section_enum = SectionID(final_state.values["current_section"])
                    current_section_id = current_section_enum.value
                    section_state = final_state.values.get("section_states", {}).get(current_section_id)

                    # fitness_buddy: resolve the section template from the agent's own
                    # registry. No section->DB-id mapping exists, so database_id=None.
                    if agent_id != "fitness_buddy":
                        raise ValueError(f"Unknown agent: {agent_id}")

                    from agents.fitness_buddy.prompts import get_section_template

                    try:
                        section_template = get_section_template(current_section_enum)
                    except (ValueError, TypeError):
                        section_template = None

                    section_data = {
                        "database_id": None,
                        "name": section_template.name if section_template else "Unknown Section",
                        "status": section_state.status.value if section_state else "pending",
                    }
                    yield f"data: {json.dumps({'type': 'section', 'content': section_data})}\n\n"
            except Exception as e:
                logger.error(f"Error getting section data: {e}")

            # If the conversation just finished, deliver the completed plan as a
            # DISTINCT event (not a chat message) so the client can render it as a
            # standalone, full-width card rather than a normal streamed bubble.
            # Independent of section data above.
            try:
                if final_state.values.get("finished") and final_state.values.get("final_output"):
                    yield f"data: {json.dumps({'type': 'final_plan', 'content': {'markdown': final_state.values['final_output']}})}\n\n"
            except Exception as e:
                logger.error(f"Error emitting final plan: {e}")

        # Log stream completion
        logger.info(f"[STREAM] Complete: agent={agent_id}, thread={kwargs['config']['configurable']['thread_id'][:8]}...")

        yield "data: [DONE]\n\n"


def _create_ai_message(parts: dict) -> AIMessage:
    sig = inspect.signature(AIMessage)
    valid_keys = set(sig.parameters)
    filtered = {k: v for k, v in parts.items() if k in valid_keys}
    # Ensure content field is always present (AIMessage requires it)
    if 'content' not in filtered:
        filtered['content'] = ""
    return AIMessage(**filtered)


def _sse_response_example() -> dict[int | str, Any]:
    return {
        status.HTTP_200_OK: {
            "description": "Server Sent Event Response",
            "content": {
                "text/event-stream": {
                    "example": "data: {'type': 'token', 'content': 'Hello'}\n\ndata: {'type': 'token', 'content': ' World'}\n\ndata: [DONE]\n\n",
                    "schema": {"type": "string"},
                }
            },
        }
    }


@router.post(
    "/{agent_id}/stream",
    response_class=StreamingResponse,
    responses=_sse_response_example(),
)
@router.post("/stream", response_class=StreamingResponse, responses=_sse_response_example())
async def stream(user_input: StreamInput, agent_id: str = DEFAULT_AGENT, request: Request = None) -> StreamingResponse:
    """
    Stream an agent's response to a user input, including intermediate messages and tokens.

    If agent_id is not provided, the default agent will be used.
    Use thread_id to persist and continue a multi-turn conversation. run_id kwarg
    is also attached to all messages for recording feedback.
    Use user_id to persist and continue a conversation across multiple threads.

    Set `stream_tokens=false` to return intermediate messages but not token-by-token.
    """
    # Must happen here, not inside message_generator: by the time the generator
    # runs, the 200 status line has already been sent.
    _get_agent_or_404(agent_id)
    return StreamingResponse(
        message_generator(user_input, agent_id, request),
        media_type="text/event-stream",
    )


@router.post("/feedback")
async def feedback(feedback: Feedback) -> FeedbackResponse:
    """
    Record feedback for a run to LangSmith.

    This is a simple wrapper for the LangSmith create_feedback API, so the
    credentials can be stored and managed in the service rather than the client.
    See: https://api.smith.langchain.com/redoc#tag/feedback/operation/create_feedback_api_v1_feedback_post
    """
    # Log feedback request
    logger.info(f"=== FEEDBACK_REQUEST: run_id={feedback.run_id} ===")
    logger.info(f"FEEDBACK_REQUEST: key={feedback.key}")
    logger.info(f"FEEDBACK_REQUEST: score={feedback.score}")
    logger.info(f"FEEDBACK_REQUEST: has_kwargs={bool(feedback.kwargs)}")
    
    try:
        client = LangsmithClient()
        kwargs = feedback.kwargs or {}
        client.create_feedback(
            run_id=feedback.run_id,
            key=feedback.key,
            score=feedback.score,
            **kwargs,
        )
        
        logger.info(f"=== FEEDBACK_SUCCESS: run_id={feedback.run_id} ===")
        return FeedbackResponse()
    except Exception as e:
        logger.error(f"=== FEEDBACK_ERROR: run_id={feedback.run_id} ===")
        logger.error(f"FEEDBACK_ERROR: {str(e)}")
        raise


@router.post("/history")
def history(input: ChatHistoryInput) -> ChatHistory:
    """
    Get chat history.
    """
    # Log history request
    logger.info(f"=== HISTORY_REQUEST: thread_id={input.thread_id} ===")

    # TODO: Hard-coding DEFAULT_AGENT here is wonky
    agent: AgentGraph = get_agent(DEFAULT_AGENT)
    try:
        state_snapshot = agent.get_state(
            config=RunnableConfig(configurable={"thread_id": input.thread_id})
        )

        # Check if state exists and has messages
        if not state_snapshot.values:
            logger.warning(f"HISTORY_WARNING: No state found for thread_id={input.thread_id}")
            return ChatHistory(messages=[])

        messages: list[AnyMessage] = state_snapshot.values.get("messages", [])
        chat_messages: list[ChatMessage] = [langchain_to_chat_message(m) for m in messages]

        # Log successful history response
        logger.info(f"=== HISTORY_SUCCESS: thread_id={input.thread_id} ===")
        logger.info(f"HISTORY_SUCCESS: message_count={len(chat_messages)}")

        return ChatHistory(messages=chat_messages)
    except Exception as e:
        logger.error(f"=== HISTORY_ERROR: thread_id={input.thread_id} ===")
        logger.error(f"HISTORY_ERROR: {str(e)}")
        raise HTTPException(status_code=500, detail="Unexpected error")


# ---------------------------------------------------------------------------
# Section Viewer: read, AI-refine and save the per-section summaries.
#
# Everything goes through the backend's service-role Supabase client. RLS blocks
# the anon key on section_states (an anon SELECT returns 0 rows), so the browser
# cannot read or write these rows itself — which is why the panel used to show
# "Failed to load content" for sections that did have content.
# ---------------------------------------------------------------------------

_REFINE_PROMPT = """You are editing one section of a FitnessBuddy intake summary: a short record of
what the USER told their coach.

Rewrite it following this instruction: {instruction}

Rules:
- Keep every fact exactly as given. Do NOT add, infer or invent anything the summary
  does not already say.
- Never drop a constraint (injuries, dietary restrictions, schedule or equipment limits),
  even when asked to make it shorter.
- Plain text only. No markdown, no preamble: return just the rewritten summary.

Section: {section}
Current summary:
{text}"""


def _require_fitness_buddy(agent_id: str) -> None:
    if agent_id != "fitness_buddy":
        raise HTTPException(
            status_code=422, detail=f"Sections are only supported for 'fitness_buddy', not {agent_id!r}"
        )


def _section_id_or_422(section_id: str):
    from agents.fitness_buddy.enums import SectionID

    try:
        return SectionID(section_id)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Unknown section: {section_id!r}")


def _row_text(row: dict | None) -> str:
    """Plain text of a section_states row. Older rows only carry it inside content."""
    if not row:
        return ""
    text = row.get("plain_text") or ""
    if not text and isinstance(row.get("content"), dict):
        text = row["content"].get("text") or ""
    return text.strip()


async def _section_rows(user_id: int, thread_id: str) -> dict[str, dict]:
    from integrations.supabase.supabase_client import SupabaseClient

    rows = await asyncio.to_thread(SupabaseClient().get_section_states, user_id, thread_id)
    return {r["section_id"]: r for r in rows}


@router.get("/sections/{agent_id}")
async def list_sections(agent_id: str, user_id: int, thread_id: str) -> dict:
    """Every section of the conversation, in order, with its status."""
    _require_fitness_buddy(agent_id)
    from agents.fitness_buddy.enums import SectionID
    from agents.fitness_buddy.prompts import get_section_template

    rows = await _section_rows(user_id, thread_id)
    sections = []
    for sid in SectionID:
        row = rows.get(sid.value) or {}
        sections.append({
            "section_id": sid.value,
            "name": get_section_template(sid).name,
            "section_name": get_section_template(sid).name,
            "status": row.get("status", "pending"),
            "is_completed": row.get("status") == "done",
            "has_content": bool(_row_text(row)),
            "updated_at": row.get("updated_at"),
        })
    return {"success": True, "sections": sections}


@router.get("/sections/{agent_id}/{section_id}")
async def get_section(agent_id: str, section_id: str, user_id: int, thread_id: str) -> dict:
    """One section's saved content, or section=None if nothing is saved for it yet."""
    _require_fitness_buddy(agent_id)
    sid = _section_id_or_422(section_id)
    row = (await _section_rows(user_id, thread_id)).get(sid.value)
    text = _row_text(row)
    if not text:
        return {"success": True, "section": None}
    return {"success": True, "section": {
        "section_id": sid.value,
        "text": text,
        "status": row.get("status"),
        "is_completed": row.get("status") == "done",
        "updated_at": row.get("updated_at"),
    }}


@router.post("/sections/{agent_id}/{section_id}/refine")
async def refine_section(agent_id: str, section_id: str, request: RefineSectionInput) -> dict:
    """Suggest a rewrite of one section. Returns the suggestion only; nothing is saved."""
    _require_fitness_buddy(agent_id)
    sid = _section_id_or_422(section_id)
    if not request.refinement_prompt.strip():
        raise HTTPException(status_code=422, detail="refinement_prompt cannot be empty")

    text = _row_text((await _section_rows(request.user_id, request.thread_id)).get(sid.value))
    if not text:
        raise HTTPException(status_code=422, detail="This section has no saved content to refine yet.")

    from agents.fitness_buddy.prompts import get_section_template
    from core.llm import get_model
    from core.models import AnthropicModelName

    prompt = _REFINE_PROMPT.format(
        instruction=request.refinement_prompt.strip(),
        section=get_section_template(sid).name,
        text=text,
    )
    resp = await get_model(AnthropicModelName.HAIKU_45).ainvoke([HumanMessage(content=prompt)])
    refined = convert_message_content_to_string(resp.content).strip()
    if not refined:
        raise HTTPException(status_code=502, detail="The model returned an empty rewrite.")
    return {"success": True, "refined_content": {"plain_text": refined}}


@router.put("/sections/{agent_id}/{section_id}")
async def save_section(agent_id: str, section_id: str, request: SaveSectionInput) -> dict:
    """Save edited content for one section.

    Writes to the conversation's checkpointed state as well as the Supabase row.
    The final plan is built from the checkpointed section_states, so saving only
    the row would change what the Section Viewer shows without changing what the
    plan is generated from.
    """
    _require_fitness_buddy(agent_id)
    sid = _section_id_or_422(section_id)
    text = request.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="text cannot be empty")

    from agents.fitness_buddy.models import SectionContent, SectionState
    from integrations.supabase.supabase_client import SupabaseClient

    agent: AgentGraph = get_agent(agent_id)
    config = RunnableConfig(configurable={"thread_id": request.thread_id, "user_id": request.user_id})
    snapshot = await agent.aget_state(config=config)
    states = dict((snapshot.values or {}).get("section_states") or {})

    row = (await _section_rows(request.user_id, request.thread_id)).get(sid.value) or {}
    status_value = row.get("status") or "in_progress"
    graph_synced = False

    if states:
        cur = states.get(sid.value)
        if isinstance(cur, dict):
            cur = SectionState.model_validate(cur)
        cur = cur.model_copy(deep=True) if cur else SectionState(section_id=sid)
        cur.content = SectionContent(content={"text": text}, plain_text=text)
        states[sid.value] = cur
        # as_node="implementation": that node's only edge is to END, so recording the
        # write as coming from it leaves the thread with no pending work. Attributing
        # it to a node with conditional edges (e.g. router) could leave a pending
        # step that the next message would resume into.
        await agent.aupdate_state(config, {"section_states": states}, as_node="implementation")
        graph_synced = True
        status_value = getattr(cur.status, "value", cur.status)

    result = await asyncio.to_thread(
        SupabaseClient().save_section_state,
        user_id=request.user_id,
        thread_id=request.thread_id,
        section_id=sid.value,
        content={"text": text},
        plain_text=text,
        status=status_value,
        satisfaction_status=row.get("satisfaction_status"),
        agent_id=agent_id,
    )
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=f"Failed to save section: {result.get('error')}")

    logger.info(f"SAVE_SECTION: {sid.value} thread={request.thread_id[:8]} graph_synced={graph_synced}")
    return {"success": True, "graph_synced": graph_synced}


@app.get("/health")
async def health_check():
    """Health check endpoint."""

    health_status = {"status": "ok"}

    if settings.LANGFUSE_TRACING:
        try:
            langfuse = Langfuse()
            health_status["langfuse"] = "connected" if langfuse.auth_check() else "disconnected"
        except Exception as e:
            logger.error(f"Langfuse connection error: {e}")
            health_status["langfuse"] = "disconnected"

    return health_status


@router.get("/business_plan/{agent_id}")
async def get_business_plan(
    agent_id: str,
    user_id: int,
    thread_id: str,
    request: Request,
):
    """
    Get business plan from database for fitness_buddy agent.
    
    Args:
        agent_id: Agent identifier (must be "fitness_buddy")
        user_id: User identifier
        thread_id: Thread/conversation identifier
        request: FastAPI Request object (for accessing app.state)
    
    Returns:
        Business plan document from database
    """
    if agent_id != "fitness_buddy":
        raise HTTPException(
            status_code=422,
            detail=f"Business plan retrieval only supported for 'fitness_buddy' agent"
        )
    
    logger.info(f"=== GET_BUSINESS_PLAN_REQUEST: agent_id={agent_id} ===")
    logger.info(f"GET_BUSINESS_PLAN: user_id={user_id}, thread_id={thread_id}")
    
    # Subscribe to Realtime for this thread if enabled
    # This ensures that when user opens BusinessPlanEditor, subscription is established
    if settings.USE_SUPABASE_REALTIME and hasattr(request.app.state, 'realtime_worker'):
        realtime_worker = request.app.state.realtime_worker
        try:
            await realtime_worker.subscribe_to_thread(
                user_id=user_id,
                thread_id=thread_id,
                agent_id=agent_id
            )
            logger.info(f"✅ GET_BUSINESS_PLAN: Realtime subscription established for thread {thread_id}")
        except Exception as e:
            logger.warning(f"⚠️ GET_BUSINESS_PLAN: Failed to subscribe to Realtime for thread {thread_id}: {e}")
    
    try:
        from integrations.supabase import SupabaseClient
        import asyncio
        
        supabase = SupabaseClient()
        loop = asyncio.get_event_loop()
        
        plan = await loop.run_in_executor(
            None,
            lambda: supabase.get_business_plan(user_id, thread_id)
        )
        
        if plan:
            logger.info(f"=== GET_BUSINESS_PLAN_SUCCESS ===")
            return {
                "success": True,
                "business_plan": plan.get("content"),
                "markdown_content": plan.get("markdown_content"),
                "created_at": plan.get("created_at"),
                "updated_at": plan.get("updated_at")
            }
        else:
            return {
                "success": False,
                "message": "Business plan not found"
            }
    except ImportError:
        logger.debug("Supabase not configured, checking agent state")
        # Fallback to agent state if Supabase not configured
        agent: AgentGraph = get_agent(agent_id)
        config = RunnableConfig(configurable={"thread_id": thread_id, "user_id": user_id})
        state_snapshot = await agent.aget_state(config=config)
        state_values = state_snapshot.values if state_snapshot.values else {}
        
        if state_values.get("business_plan"):
            return {
                "success": True,
                "business_plan": state_values["business_plan"],
                "message": "Business plan retrieved from agent state"
            }
        else:
            return {
                "success": False,
                "message": "Business plan not found"
            }
    except Exception as e:
        logger.error(f"=== GET_BUSINESS_PLAN_ERROR ===")
        logger.error(f"GET_BUSINESS_PLAN_ERROR: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to get business plan: {str(e)}")


@router.post("/business_plan/{agent_id}")
async def save_business_plan(agent_id: str, body: SaveBusinessPlanInput):
    """Persist a user-edited final plan back to Supabase business_plans.

    Straight write, no LLM: the plan card is edited in place in the UI and saved
    here. This goes through the backend rather than the browser's Supabase client
    on purpose — RLS blocks the anon key on business_plans (verified: anon SELECT
    returns 0 rows while the service role sees every row), so a direct client-side
    write would silently no-op.
    """
    if agent_id != "fitness_buddy":
        raise HTTPException(
            status_code=422,
            detail="Business plan saving only supported for 'fitness_buddy' agent",
        )

    logger.info(
        f"SAVE_BUSINESS_PLAN: user_id={body.user_id}, thread_id={body.thread_id}, "
        f"length={len(body.markdown)}"
    )
    try:
        from integrations.supabase.supabase_client import SupabaseClient

        # content and markdown_content are both plain markdown here, matching what
        # implementation.py writes when it first generates the plan.
        SupabaseClient().save_business_plan(
            user_id=body.user_id,
            thread_id=body.thread_id,
            content=body.markdown,
            markdown_content=body.markdown,
            agent_id="fitness_buddy",
        )
        return {"success": True, "message": "Plan saved"}
    except Exception as e:
        logger.error(f"SAVE_BUSINESS_PLAN_ERROR: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to save plan: {e}")


app.include_router(router)

from langchain.chat_models import init_chat_model
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.runtime import Runtime

from app.modules.ask.agent.prompts import RESPONSE_STYLE_RULES, build_system_prompt
from app.modules.ask.agent.output import TeacherIdRedactor, stream_answer
from app.modules.ask.agent.schemas import LzuAgentContext, LzuAgentState
from app.core.model_context import estimate_text_tokens, with_images
from app.core.agent_runtime import check_input
from app.core.context_budget import node_budget
from app.core.config import settings
from app.core.logging import get_logger
from app.modules.memory.context import MemorySelection, fit_memory_messages

logger = get_logger(__name__)

NODE_PROMPT = """
【当前节点：通用问答与科研交流】
1. 直接输出自然、友好、有帮助的中文回答，不要解释规则。
2. 可以直接回答日常常识、运动饮食、学习生活、编程技术、通用科研建议与选题规划等各类问题。
3. 不要每轮都自我介绍，也不要生硬地把话题往“查教师资料”上引导；只有用户确实在追问具体校内教师信息时，才说明可针对具体学院或方向检索公开资料，其他问题一律不要附加此类提醒。
""".strip()

SYSTEM_MESSAGE = build_system_prompt(NODE_PROMPT) + "\n" + RESPONSE_STYLE_RULES



def init_chitchat_agent():
    model = init_chat_model(
        model=settings.llm.chat_model,
        model_provider="deepseek",
        api_key=settings.llm.api_key,
        timeout=45,
        max_retries=0,
        max_tokens=2048,
        extra_body={"thinking": {"type": "disabled"}},
    )

    async def chitchat(state: LzuAgentState, runtime: Runtime[LzuAgentContext]) -> dict:
        context = runtime.context
        public = TeacherIdRedactor(context.answer_teacher_ids)
        history = [message.model_copy(update={"content": public.clean(message.text)}) for message in state["messages"][:-1] if not context.new_topic]
        question = state["messages"][-1].text
        current = with_images(HumanMessage(content=public.clean(question)), context.image_inputs)
        messages = fit_memory_messages(
            [*history, current],
            node_budget("ask.chat") - estimate_text_tokens(SYSTEM_MESSAGE) - 8,
            MemorySelection(response_preferences=context.memory.response_preferences),
            clean=public.clean,
        )
        batch = [SystemMessage(content=SYSTEM_MESSAGE), *messages]
        response = await stream_answer(model, check_input("ask.chat", batch), public)
        context.output_incomplete = bool(response.response_metadata.get("output_incomplete"))
        return {
            "messages": [response],
            "route": "general",
            "verified_status": "answered",
            "verified_answer": response.text,
            "verified_citations": [],
            "verified_teacher_ids": [],
            "output_incomplete": context.output_incomplete,
        }

    return chitchat

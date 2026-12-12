from typing import Any

from langchain_openai import ChatOpenAI
from tracing.otel_config import trace_agent_call


class SynthesizerAgent:
    """确定性组装待审回答；所有文本在此节点之后统一接受合规检查。"""

    def __init__(self, llm: ChatOpenAI):
        # 保留构造接口；业务 Agent 已生成回答，无需再调用模型。
        pass

    @trace_agent_call("synthesizer")
    async def process(self, state: dict[str, Any]) -> dict[str, Any]:
        sub_results = dict(state.get("sub_results") or {})
        response = state.get("final_response", "")
        decision = state.get("handoff_decision") or {}
        action = decision.get("action")
        if action in {"approve", "reject", "need_info", "cancel"}:
            messages = {
                "approve": "人工审核已批准。当前为演示环境，未执行真实退款。",
                "reject": "人工审核未通过。",
                "need_info": "人工审核需要您补充信息。",
                "cancel": "您的退款申请已撤回。",
            }
            note = str(decision.get("note") or "").strip()[:500]
            suffix = (
                f" 客服说明：{note}"
                if note and action in {"reject", "need_info"}
                else ""
            )
            response = messages[action] + suffix
            # 无动态备注的审核结果是固定话术；动态备注仍需完整检查。
            sub_results.pop("fixed_reply", None)
            if not suffix:
                sub_results["fixed_reply"] = response
        elif state.get("current_agent") == "knowledge_rag":
            references = [
                f"{item['source']}：{item['content']}"
                for item in sub_results.get("knowledge_rag_context", [])[:3]
                if item.get("source") and item.get("content")
            ]
            if references:
                response += "\n\n参考片段：\n" + "\n".join(references)
            if sub_results.get("handoff_required"):
                response += "\n\n如需人工协助，请联系人工客服或提交工单。"

        return {"final_response": response, "sub_results": sub_results}

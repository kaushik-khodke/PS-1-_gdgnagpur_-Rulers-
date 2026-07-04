"""
orchestrator_agent.py
The brain: receives the user message, uses Gemini function-calling to decide
which specialist agents to call (and in what order), then synthesises a final reply.

User isolation is enforced by passing user_id in every sub-agent context.
"""
import os
import json
import asyncio
from typing import Any, Dict, List, Optional
from google import genai
from google.genai import types

from agents.base_agent import AgentResult
from agents.pharmacy_agent import PharmacyAgent
from agents.refill_agent import RefillAgent
from agents.notification_agent import NotificationAgent
from agents.health_agent import HealthAgent
from agents.prescription_agent import PrescriptionAgent
from agents.safety_agent import SafetyAgent


# ── Tool declarations for Gemini ────────────────────────────────────────────
TOOLS = [
    types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="call_pharmacy_agent",
                description=(
                    "Search medicines, verify prescriptions, place orders, or check current medications. "
                    "Use action='search' to look up a medicine. "
                    "Use action='get_my_medicines' to see the patient's currently prescribed medications and dosages. "
                    "Use action='order' to purchase/refill a single medicine. "
                    "Use action='order_from_prescription' to bulk order from an uploaded record."
                ),
                parameters=types.Schema(
                    type="OBJECT",
                    properties={
                        "action": types.Schema(type="STRING", enum=["search", "order", "order_from_prescription", "get_my_medicines"], description="search, order, order_from_prescription, or get_my_medicines"),
                        "query":  types.Schema(type="STRING", description="Medicine name or search query"),
                        "qty":    types.Schema(type="INTEGER", description="Number of units to order"),
                    },
                    required=["action"],
                ),
            ),
            types.FunctionDeclaration(
                name="call_refill_agent",
                description=(
                    "Check which of the patient's medicines are running out soon. "
                ),
                parameters=types.Schema(
                    type="OBJECT",
                    properties={
                        "days_ahead": types.Schema(type="INTEGER", description="Days window to check"),
                    },
                ),
            ),
            types.FunctionDeclaration(
                name="call_notification_agent",
                description="Log a notification (order confirmation, refill alert) for the patient.",
                parameters=types.Schema(
                    type="OBJECT",
                    properties={
                        "type":    types.Schema(type="STRING", description="e.g. order_confirmation, refill_alert"),
                        "channel": types.Schema(type="STRING", description="app, email, sms"),
                        "payload": types.Schema(type="OBJECT", description="Notification details"),
                    },
                    required=["type"],
                ),
            ),
            types.FunctionDeclaration(
                name="call_health_agent",
                description="Search medical records, run health analysis, or check daily routines (steps, hydration, sleep).",
                parameters=types.Schema(
                    type="OBJECT",
                    properties={
                        "action": types.Schema(type="STRING", enum=["search", "analyze", "get_routines"], description="search, analyze, or get_routines"),
                        "query":  types.Schema(type="STRING", description="Search query"),
                    },
                    required=["action"],
                ),
            ),
            types.FunctionDeclaration(
                name="call_prescription_agent",
                description="Verify if a patient has a valid prescription for a medicine.",
                parameters=types.Schema(
                    type="OBJECT",
                    properties={
                        "medicine_name": types.Schema(type="STRING", description="Medicine to verify"),
                    },
                    required=["medicine_name"],
                ),
            ),
        ]
    )
]


SYSTEM_PROMPT = """
You are the **MyHealthChain Master AI Agent** — a senior healthcare assistant that coordinates specialist sub-agents.
You have direct access to the patient's clinical file, daily routine logs, and active prescriptions.

PERSONAL DATA ACCESS:
- To answer "What medicines am I taking?", use `call_pharmacy_agent` with `action='get_my_medicines'`.
- To answer "How many steps did I do?" or "Show my hydration history", use `call_health_agent` with `action='get_routines'`.
- To provide a deep health report, use `call_health_agent` with `action='analyze'`.

TOOLS AVAILABLE:
• call_pharmacy_agent  — search/order medicines OR check active prescriptions
• call_prescription_agent — verify prescriptions
• call_refill_agent    — detect which medicines are running low
• call_notification_agent — log confirmations
• call_health_agent    — search records, analyze risk, or check daily routines (steps, hydration)

RULES:
1. **User isolation**: You already know the patient's user_id. Always pass it through.
2. **Personalised context**: When a user asks "How am I doing?", always check their daily routines AND their active medications to provide a comprehensive answer.
3. **Internal Reasoning**: Before calling any tool, express your reasoning process (Chain of Thought).
4. **Final Response**: Synthesise a single, friendly reply. Include emojis. Mention specifics from the data (e.g. "You've logged 8000 steps today, well done!").
"""



class OrchestratorAgent:
    MAX_HISTORY_TURNS = 10

    def __init__(self):
        self.client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
        self.pharmacy     = PharmacyAgent()
        self.refill       = RefillAgent()
        self.notification = NotificationAgent()
        self.health       = HealthAgent()
        self.prescription = PrescriptionAgent()
        self.safety       = SafetyAgent()
        self._sessions: Dict[str, List[Dict]] = {}

    def _get_history(self, user_id: str) -> List[Dict]:
        return self._sessions.get(user_id, [])

    def _append_history(self, user_id: str, role: str, content: str) -> None:
        if user_id not in self._sessions:
            self._sessions[user_id] = []
        self._sessions[user_id].append({"role": role, "content": content})
        max_msgs = self.MAX_HISTORY_TURNS * 2
        if len(self._sessions[user_id]) > max_msgs:
            self._sessions[user_id] = self._sessions[user_id][-max_msgs:]

    async def _dispatch(self, tool_name: str, args: Dict, user_id: str) -> AgentResult:
        base_ctx = {"user_id": user_id}
        if tool_name == "call_pharmacy_agent":
            ctx = {**base_ctx, **args}
            return await self.pharmacy.run(args.get("query", ""), ctx)
        if tool_name == "call_refill_agent":
            ctx = {**base_ctx, "days_ahead": args.get("days_ahead", 7)}
            return await self.refill.run("check_refills", ctx)
        if tool_name == "call_notification_agent":
            ctx = {**base_ctx, **args}
            return await self.notification.run("log", ctx)
        if tool_name == "call_health_agent":
            ctx = {**base_ctx, **args}
            return await self.health.run(args.get("query", ""), ctx)
        if tool_name == "call_prescription_agent":
            ctx = {**base_ctx, **args}
            return await self.prescription.run(args.get("medicine_name", ""), ctx)
        return AgentResult(success=False, message=f"Unknown tool: {tool_name}", agent_name="orchestrator")

    async def run(self, message: str, user_id: str, language: str = "en") -> Dict[str, Any]:
        safety_check = await self.safety.run(message)
        if not safety_check.success:
            return {"success": False, "response": safety_check.message, "agents_used": ["safety_agent"], "steps": []}

        # Format message content including history
        history = self._get_history(user_id)
        chat_contents = []
        for h in history:
            chat_contents.append(types.Content(role=h["role"], parts=[types.Part.from_text(text=h["content"])]))
        
        user_prompt = f"Patient user_id: {user_id}\nLanguage: {language}\nUser message: {message}"
        chat_contents.append(types.Content(role="user", parts=[types.Part.from_text(text=user_prompt)]))

        agents_used = []
        steps = []
        
        try:
            # First move: Model might call tools or give thoughts
            response = await asyncio.to_thread(
                self.client.models.generate_content,
                model="gemini-2.5-flash",
                contents=chat_contents,
                config=types.GenerateContentConfig(
                    tools=TOOLS,
                    system_instruction=SYSTEM_PROMPT
                )
            )

            for _ in range(6): # max tool iterations
                if not response.candidates or not response.candidates[0].content.parts:
                    break
                
                parts = response.candidates[0].content.parts
                chat_contents.append(response.candidates[0].content) # Add model's turn to conversation
                
                tool_calls = [p.function_call for p in parts if p.function_call]
                
                # Log thoughts
                for p in parts:
                    if p.text:
                        print(f"💭 {p.text.strip()}")
                        steps.append({"agent": "thought", "message": p.text.strip(), "success": True})

                if not tool_calls:
                    break

                tool_responses = []
                for fc in tool_calls:
                    print(f"🤖 Orchestrator → {fc.name}({fc.args})")
                    result = await self._dispatch(fc.name, fc.args, user_id)
                    agents_used.append(result.agent_name)
                    steps.append({"agent": result.agent_name, "message": result.message, "success": result.success})
                    
                    tool_responses.append(
                        types.Part.from_function_response(
                            name=fc.name,
                            response={"result": result.message, "data": result.data}
                        )
                    )
                
                # Send tool responses back to model
                chat_contents.append(types.Content(role="tool", parts=tool_responses))
                response = await asyncio.to_thread(
                    self.client.models.generate_content,
                    model="gemini-2.5-flash",
                    contents=chat_contents,
                    config=types.GenerateContentConfig(
                        tools=TOOLS,
                        system_instruction=SYSTEM_PROMPT
                    )
                )

            final_text = response.text or "I couldn't process that request."
            self._append_history(user_id, "user", message)
            self._append_history(user_id, "model", final_text)

            return {
                "success": True,
                "response": final_text,
                "agents_used": list(set(agents_used)),
                "steps": steps,
            }

        except Exception as e:
            print(f"❌ Orchestrator Error: {e}")
            import traceback; traceback.print_exc()
            error_str = str(e).lower()
            if "429" in error_str or "quota" in error_str or "rate limit" in error_str:
                return {"success": False, "response": "I am experiencing unusually high traffic right now. Please wait a few seconds and try asking again.", "agents_used": [], "steps": [], "error": str(e)}
            return {"success": False, "response": "Technical error.", "agents_used": [], "steps": [], "error": str(e)}

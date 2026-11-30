from providers.llm.mock_llm import MockLLM


class FastSummaryLLM(MockLLM):
    def complete_with_tools(self, prompt, tools, tool_choice="auto", temperature=None):
        self._call_count += 1
        self._last_prompt = prompt
        source = prompt.split("Current source:\n", 1)[1].split("\n\nExisting memory context:", 1)[0]
        return [{"tool": "summarize_session", "input": {
            "events_with_dates": "", "facts_and_details": source,
            "preferences": "", "plans_and_intentions": "",
        }}]

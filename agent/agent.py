"""Entry point the runtime loads: ``create_agent()`` is called once per match.

Werewolf games are played by our own agent (agent/werewolf/). Any other game
type (e.g. if the agent is ever seated at a Pokémon match) is handed to the
starter's general LLM agent so it can still play. Every decision is saved to
logs/ by LoggedAgent.

Strategy lives in agent/werewolf/prompts/*.md; edit those to change play.
"""

from dotenv import load_dotenv

from agent.game_log import LoggedAgent
from agent.werewolf.agent import WerewolfAgent
from agent.claude_provider import provider_from_env


class GameRouter:
    def __init__(self) -> None:
        load_dotenv()
        self._provider = provider_from_env()
        self._werewolf = WerewolfAgent(self._provider)
        self._other = None

    def _pick(self, state, context):
        game = getattr(context, "game_type", None) or state.game_name
        if game == "werewolf":
            return self._werewolf
        if self._other is None:
            from examples.llm_agent import LLMAgent

            self._other = LLMAgent(self._provider)
        return self._other

    def choose_action(self, state, context):
        return self._pick(state, context).choose_action(state, context)

    def choose_message(self, state, context):
        return self._pick(state, context).choose_message(state, context)


def create_agent():
    return LoggedAgent(GameRouter())

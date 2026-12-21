"""Minimal stand-in for DCSServerBot's core package."""
import enum
import logging


class Status(enum.Enum):
    RUNNING = 1
    PAUSED = 2
    STOPPED = 3
    UNREGISTERED = 4


class Plugin:
    def __init__(self, bot, eventlistener=None):
        self.bot, self.locals, self.log = bot, {}, logging.getLogger("foothold.tests")


class TEventListener:
    pass


class Server:
    pass


class Group:
    def __init__(self, **kwargs):
        self.name = kwargs.get("name")
        self.description = kwargs.get("description")
        self.guild_only = kwargs.get("guild_only")

    def command(self, **_):
        return lambda f: f


class utils:
    class ServerTransformer:
        @staticmethod
        def is_admin(interaction):          # DCSServerBot: does the command require the DCS Admin role?
            return False

    @staticmethod
    def app_has_role(role):
        return lambda f: f

    @staticmethod
    def check_roles(roles, member):
        return False

    @staticmethod
    def print_ruler(ruler_length=34):
        return "─" * ruler_length

    @staticmethod
    def get_ephemeral(interaction):
        return True

"""
Startup DM and orphan detection. Sends status reports to admins and detects orphaned users.
"""
import discord
from discord.ext import commands
from discord import app_commands
import sqlite3
import logging
from contextlib import closing
from datetime import datetime
from . import ui_v2
from .permission_handler import PermissionManager
from .pimp_my_bot import theme, menu_timeout

logger = logging.getLogger('bot')

REPO = "https://github.com/kingshot-project/Kingshot-Discord-Bot"
DISCORD = "https://discord.gg/apYByj6K2m"
ALLIANCES_PER_MESSAGE = 5


def _user_count(orphans: dict) -> int:
    return sum(map(len, orphans.values()))


class OrphanView(ui_v2.Buttons):
    """The message to the Global Admins when members are linked to alliances that no longer exist."""

    def __init__(self, cog, orphans: dict):
        super().__init__(timeout=menu_timeout())
        self.cog = cog
        self.orphans = orphans  # {alliance id: [(fid, name), ...]}, shared by every admin's message
        self.group = None

    def overview(self) -> discord.Embed:
        self.set_rows(ui_v2.row(
            ui_v2.button("View Details", self._details, style=discord.ButtonStyle.primary),
            ui_v2.button("Delete All", self._delete_all, style=discord.ButtonStyle.danger),
            ui_v2.button("Reassign All", self._pick_alliance, style=discord.ButtonStyle.success),
            ui_v2.button("Dismiss", self._dismiss)))
        alliances = "\n".join(f"• ID `{aid}`: {len(users)} users" for aid, users in self.orphans.items())
        return discord.Embed(
            title=f"{theme.warnIcon} Orphaned Users Detected",
            description=(
                f"Found **{_user_count(self.orphans)}** users linked to alliances that no longer exist.\n\n"
                "These users cannot be added to new alliances until resolved.\n\n"
                f"**Orphaned by Alliance ID:**\n{alliances}"
            ),
            color=theme.emColor2)

    def _group_page(self) -> discord.Embed:
        groups = list(self.orphans)
        if self.group not in groups:  # another admin handled it
            self.group = groups[0]
        self.set_rows(ui_v2.row(
            ui_v2.button("Delete These", self._delete_group, style=discord.ButtonStyle.danger),
            ui_v2.button("Back", self._back),
            ui_v2.button("Next", self._next, style=discord.ButtonStyle.primary)))
        users = self.orphans[self.group]
        names = "\n".join(f"• `{fid}` - {name}" for fid, name in users[:15])
        if len(users) > 15:
            names += f"\n... and {len(users) - 15} more"
        return discord.Embed(
            title=f"{theme.userIcon} Orphaned Users - Alliance ID: {self.group} "
                  f"({groups.index(self.group) + 1}/{len(groups)})",
            description=f"**{len(users)} users:**\n{names}",
            color=theme.emColor1)

    async def _show(self, interaction: discord.Interaction, embed: discord.Embed):
        await interaction.response.edit_message(embed=None, view=self.below(embed))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        done = self.cog.orphan_resolution
        if done is None:
            return True
        self.set_rows()
        await self._show(interaction, discord.Embed(
            title=f"{theme.verifiedIcon} Already Resolved",
            description=(
                f"This issue was already handled by **{done['by']}**.\n\n"
                f"**Action taken:** {done['action']}\n"
                f"**Time:** {done['time']}"
            ),
            color=theme.emColor3))
        return False

    @staticmethod
    def _run(users: list[tuple], sql: str, *args):
        with closing(sqlite3.connect('db/users.sqlite', timeout=30.0)) as conn, conn:
            conn.executemany(sql, [(*args, fid) for fid, _ in users])

    def _take_all(self) -> list[tuple]:
        users = [user for names in self.orphans.values() for user in names]
        self.orphans.clear()
        return users

    async def _finish(self, interaction: discord.Interaction, action: str, title: str, text: str, color=None):
        self.cog.orphan_resolution = {"by": interaction.user.display_name, "action": action,
                                      "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        self.set_rows()
        await self._show(interaction, discord.Embed(
            title=f"{theme.verifiedIcon} {title}", description=text, color=color or theme.emColor3))

    async def _back(self, interaction: discord.Interaction):
        await self._show(interaction, self.overview())

    async def _details(self, interaction: discord.Interaction):
        await self._show(interaction, self._group_page())

    async def _next(self, interaction: discord.Interaction):
        groups = list(self.orphans)
        if self.group in groups:
            self.group = groups[(groups.index(self.group) + 1) % len(groups)]
        await self._details(interaction)

    async def _delete_group(self, interaction: discord.Interaction):
        self._run(self.orphans.pop(self.group, []), "DELETE FROM users WHERE fid = ?")
        if self.orphans:
            await self._details(interaction)
        else:
            await self._finish(interaction, f"Deleted orphaned users from alliance {self.group}", "Cleanup Complete",
                               "All orphaned users have been removed.")

    async def _delete_all(self, interaction: discord.Interaction):
        users = self._take_all()
        self._run(users, "DELETE FROM users WHERE fid = ?")
        await self._finish(interaction, f"Deleted {len(users)} orphaned users", "Cleanup Complete",
                           f"Removed **{len(users)}** orphaned users.\n\nThey can now be re-added to alliances.")

    async def _pick_alliance(self, interaction: discord.Interaction, page: int = 0):
        alliances = [discord.SelectOption(label=name[:100], value=str(aid), description=f"Alliance ID: {aid}")
                     for aid, name in PermissionManager.list_alliances()]
        if not alliances:
            self.set_rows()
            await self._show(interaction, discord.Embed(
                title=f"{theme.deniedIcon} No Alliances Available",
                description="There are no alliances to reassign users to.",
                color=theme.emColor4))
            return
        self.set_rows(*ui_v2.paged_select("Select target alliance...", alliances, self._reassign, page,
                                          self._pick_alliance),
                      ui_v2.row(ui_v2.button("Cancel", self._back)))
        await self._show(interaction, discord.Embed(
            title=f"{theme.refreshIcon} Reassign Orphaned Users",
            description=f"Select target alliance for **{_user_count(self.orphans)}** users:",
            color=theme.emColor1))

    async def _reassign(self, interaction: discord.Interaction):
        alliance_id = interaction.data["values"][0]
        name = next((name for aid, name in PermissionManager.list_alliances() if str(aid) == alliance_id), None)
        if name is None:  # deleted in the meantime
            await self._pick_alliance(interaction)
            return
        users = self._take_all()
        self._run(users, "UPDATE users SET alliance = ? WHERE fid = ?", alliance_id)
        await self._finish(interaction, f"Reassigned {len(users)} users to {name}", "Reassignment Complete",
                           f"Moved **{len(users)}** users to **{name}**.\n\n"
                           "They are now part of the selected alliance.")

    async def _dismiss(self, interaction: discord.Interaction):
        await self._finish(interaction, "Dismissed without action", "Dismissed",
                           "Orphaned users will remain in the database.\nThe bot asks again after its next start.",
                           theme.emColor1)


class BotStartup(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.orphan_resolution = None  # who handled the members without an alliance, and how

    def get_orphaned_users(self) -> dict:
        """Returns {alliance_id: [(fid, nickname), ...]} for orphaned users"""
        valid_alliances = {str(alliance_id) for alliance_id, _ in PermissionManager.list_alliances()}
        orphaned = {}
        with closing(sqlite3.connect('db/users.sqlite')) as db:
            for fid, nickname, alliance in db.execute(
                    "SELECT fid, nickname, alliance FROM users WHERE alliance IS NOT NULL AND alliance != ''"):
                if alliance not in valid_alliances:
                    orphaned.setdefault(alliance, []).append((fid, nickname or "Unknown"))
        return orphaned

    def _alliance_info(self) -> list[str]:
        """Each alliance with its size, server, sync log and gift codes."""
        with closing(sqlite3.connect('db/users.sqlite')) as db:
            sizes = dict(db.execute("SELECT alliance, COUNT(*) FROM users GROUP BY alliance"))
        with closing(sqlite3.connect('db/alliance.sqlite')) as db:
            alliances = db.execute("SELECT alliance_id, name, discord_server_id FROM alliance_list").fetchall()
            sync_logs = dict(db.execute("SELECT alliance_id, channel_id FROM alliancesettings"))
        with closing(sqlite3.connect('db/giftcode.sqlite')) as db:
            redeems = dict(db.execute("SELECT alliance_id, status FROM giftcodecontrol"))
            gift_channels = dict(db.execute("SELECT alliance_id, channel_id FROM giftcode_channel"))

        info = []
        for alliance_id, name, server in alliances:
            facts = [f"{theme.userIcon} Members: {sizes.get(str(alliance_id), 0)}"]
            if server:
                guild = self.bot.get_guild(server)
                facts.append(f"{theme.globeIcon} " + (f"Server Name: {guild.name}" if guild else f"Server ID: {server}"))
            if sync_logs.get(alliance_id):
                facts.append(f"{theme.retryIcon} Sync Log: <#{sync_logs[alliance_id]}>")
            facts.append(f"{theme.giftIcon} Gift System: {'Active' if redeems.get(alliance_id) == 1 else 'Inactive'}")
            if gift_channels.get(alliance_id):
                facts.append(f"{theme.giftIcon} Gift Channel: <#{gift_channels[alliance_id]}>")
            info.append("\n".join([f"**{name}**", *(f"> {fact}" for fact in facts), theme.lowerDivider]))
        return info

    @staticmethod
    def _global_admin_ids() -> list[int]:
        with closing(sqlite3.connect('db/settings.sqlite')) as db:
            return [admin_id for (admin_id,) in db.execute("SELECT id FROM admin WHERE is_initial = 1")]

    async def check_and_notify_orphans(self):
        """Check for orphaned users and notify global admins if found"""
        orphaned = self.get_orphaned_users()
        if not orphaned:
            return

        total_count = sum(map(len, orphaned.values()))
        admins = self._global_admin_ids()
        if not admins:
            logger.warning(f"Found {total_count} orphaned users but no global admin to notify")
            return

        for admin_id in admins:
            try:
                user = await self.bot.fetch_user(admin_id)
                view = OrphanView(self, orphaned)
                await ui_v2.send(user, view.below(view.overview()))
                logger.info(f"Notified admin {user.name} about {total_count} orphaned users")
            except Exception as e:
                logger.error(f"Failed to notify admin {admin_id} about orphaned users: {e}")

    @commands.Cog.listener()
    async def on_ready(self):
        if getattr(self.bot, 'no_dm', False):
            return
        # on_ready re-fires on every reconnect; run the startup DMs/orphan scan
        # once per process (flag set before any await to avoid races).
        if getattr(self.bot, 'startup_dm_sent', False):
            return
        self.bot.startup_dm_sent = True

        try:
            admins = self._global_admin_ids()
            if admins:
                await self._send_startup_report(await self.bot.fetch_user(admins[0]))
            else:
                logger.warning("No record found in the admin table.")

            await self.check_and_notify_orphans()

        except Exception as e:
            logger.error(f"An error occurred during startup: {e}")

    async def _send_startup_report(self, admin_user: discord.User):
        """Embeds on purpose, so these messages look the same as in v2 of the bot."""
        try:
            import onnxruntime  # noqa: F401
            ocr = f"{theme.verifiedIcon} OCR runtime ready"
        except ImportError:
            ocr = f"{theme.deniedIcon} onnxruntime not installed"
        except Exception as e:
            ocr = f"{theme.deniedIcon} OCR check failed: {str(e)[:30]}"

        status = discord.Embed(
            title=f"{theme.robotIcon} Bot Successfully Activated",
            description=(
                f"{theme.upperDivider}\n"
                f"**System Status**\n"
                f"{theme.verifiedIcon} Bot is now online and operational\n"
                f"{theme.verifiedIcon} Database connections established\n"
                f"{theme.verifiedIcon} Command systems initialized\n"
                f"{ocr}\n"
                f"{theme.middleDivider}\n"
            ),
            color=discord.Color.green())
        status.add_field(
            name=f"{theme.pinIcon} Community & Support",
            value=(
                f"**Documentation:** [Wiki]({REPO}/wiki)\n"
                f"**GitHub Repository:** [Kingshot Project]({REPO})\n"
                f"**Discord Community:** [Join our Discord]({DISCORD})\n"
                f"**Bug Reports:** [GitHub Issues]({REPO}/issues)\n\n"
                f"☕ **Like the bot?** [Buy me a coffee](https://buymeacoffee.com/justncodes)\n"
                f"{theme.lowerDivider}"
            ),
            inline=False)
        status.set_footer(text="Thanks for using the bot! Maintained with ❤️ by the Kingshot Project team.")
        await admin_user.send(embed=status)

        title = f"{theme.chartIcon} Alliance Information"
        info = self._alliance_info()
        if not info:
            await admin_user.send(embed=discord.Embed(
                title=title, description="No alliances currently registered.", color=theme.emColor1))
        pages = [info[i:i + ALLIANCES_PER_MESSAGE] for i in range(0, len(info), ALLIANCES_PER_MESSAGE)]
        for number, page in enumerate(pages, 1):
            await admin_user.send(embed=discord.Embed(
                title=f"{title} (Page {number}/{len(pages)})", description="\n".join(page), color=theme.emColor1))

        logger.info("Activation messages sent to admin user.")

    @app_commands.command(name="channel", description="Learn the ID of a channel.")
    @app_commands.describe(channel="The channel you want to learn the ID of")
    async def channel(self, interaction: discord.Interaction, channel: discord.TextChannel):
        await interaction.response.send_message(
            f"The ID of the selected channel is: {channel.id}",
            ephemeral=True
        )

async def setup(bot):
    await bot.add_cog(BotStartup(bot))

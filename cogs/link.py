import os
import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

RANK_ROLES = ["Ruby", "Diamond", "Platinum", "Gold", "Silver", "Bronze", "Ukendt"]

RANK_COLORS = {
    "Ruby":     0xE8003D,
    "Diamond":  0x00E5FF,
    "Platinum": 0x4DD0E1,
    "Gold":     0xFFD700,
    "Silver":   0xB0BEC5,
    "Bronze":   0xCD7F32,
    "Ukendt":   0x616161,
}

# Maps substrings from API response → Discord role name
RANK_MAP = {
    "ruby":     "Ruby",
    "diamond":  "Diamond",
    "platinum": "Platinum",
    "gold":     "Gold",
    "silver":   "Silver",
    "bronze":   "Bronze",
}

FINALS_API_BASE = "https://api.the-finals-leaderboard.com/v1/leaderboard"
FINALS_SEASON = os.getenv("FINALS_SEASON", "s10")
FINALS_PLATFORM = os.getenv("FINALS_PLATFORM", "crossplay")


async def fetch_player(session: aiohttp.ClientSession, ingame_name: str) -> dict | None:
    url = f"{FINALS_API_BASE}/{FINALS_SEASON}/{FINALS_PLATFORM}"
    params = {"name": ingame_name}
    async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
        if resp.status != 200:
            return None
        data = await resp.json()
        entries = data.get("data", [])
        for entry in entries:
            if entry.get("name", "").lower() == ingame_name.lower():
                return entry
    return None


def resolve_rank(player_data: dict | None) -> str:
    if not player_data:
        return "Ukendt"
    league = player_data.get("league", "") or ""
    for key, role_name in RANK_MAP.items():
        if key in league.lower():
            return role_name
    return "Ukendt"


async def ensure_rank_roles(guild: discord.Guild) -> dict[str, discord.Role]:
    existing = {r.name: r for r in guild.roles}
    role_map: dict[str, discord.Role] = {}
    for rank in RANK_ROLES:
        if rank in existing:
            role_map[rank] = existing[rank]
        else:
            role_map[rank] = await guild.create_role(
                name=rank,
                color=discord.Color(RANK_COLORS[rank]),
                reason="The Finals rang-rolle oprettet automatisk",
            )
    return role_map


async def apply_rank(member: discord.Member, rank: str, role_map: dict[str, discord.Role]) -> None:
    rank_role_ids = {r.id for r in role_map.values()}
    to_remove = [r for r in member.roles if r.id in rank_role_ids]
    if to_remove:
        await member.remove_roles(*to_remove, reason="Opdaterer rang-rolle")
    await member.add_roles(role_map[rank], reason=f"The Finals rang: {rank}")


class LinkModal(discord.ui.Modal, title="Link din The Finals konto"):
    ingame_name = discord.ui.TextInput(
        label="Dit in-game navn",
        placeholder="F.eks. Player#1234",
        min_length=3,
        max_length=64,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)

        name = self.ingame_name.value.strip()
        guild = interaction.guild
        member = interaction.user

        async with aiohttp.ClientSession() as session:
            player_data = await fetch_player(session, name)

        rank = resolve_rank(player_data)

        db = interaction.client.database
        await db.link_account(member.id, guild.id, name)

        nick_set = True
        try:
            await member.edit(nick=name, reason="The Finals konto linket")
        except discord.Forbidden:
            nick_set = False

        role_map = await ensure_rank_roles(guild)
        await apply_rank(member, rank, role_map)

        color = RANK_COLORS.get(rank, 0x616161)
        description = f"Din rang er sat til **{rank}**."
        if not nick_set:
            description += "\n⚠️ Kunne ikke ændre dit kælenavn — flyt bottens rolle over din rolle i serverindstillinger."
        else:
            description = f"Dit kælenavn er sat til **{name}**.\n" + description

        embed = discord.Embed(
            title="Konto linket!",
            description=description,
            color=color,
        )
        if player_data:
            embed.set_footer(text=f"Rang hentet fra The Finals leaderboard · Sæson {FINALS_SEASON.upper()}")
        else:
            embed.set_footer(text="Ingen rangdata fundet – tildelt rollen Ukendt.")

        await interaction.followup.send(embed=embed, ephemeral=True)


class LinkView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Link konto",
        style=discord.ButtonStyle.primary,
        emoji="🎮",
        custom_id="link_account_button",
    )
    async def link_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(LinkModal())


class Link(commands.Cog, name="link"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        self.bot.add_view(LinkView())
        self.auto_sync_ranks.start()

    def cog_unload(self) -> None:
        self.auto_sync_ranks.cancel()

    @app_commands.command(name="link", description="Sender konto-link boksen til denne kanal (kun admin)")
    @app_commands.default_permissions(administrator=True)
    async def setup_link(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title="🎮 Link din The Finals konto",
            description=(
                "Tryk på knappen herunder for at linke din in-game konto til din Discord-profil.\n\n"
                "**Hvad sker der?**\n"
                "• Dit Discord-kælenavn ændres til dit in-game tag\n"
                "• Du tildeles automatisk en rolle svarende til din nuværende rang\n\n"
                "Obs: Hvis du ikke er i top 10000 på leaderboardet vil dit rank blive sat til Ukendt"
            ),
            color=0xE8003D,
        )
        embed.set_footer(text="The Finals DK Bot · Rang hentes fra det officielle leaderboard")
        await interaction.channel.send(embed=embed, view=LinkView())
        await interaction.response.send_message("Konto-link boksen er sendt!", ephemeral=True)

    @app_commands.command(name="sync-ranks", description="Synkroniserer alle linkede brugeres rang (kun admin)")
    @app_commands.default_permissions(administrator=True)
    async def sync_ranks(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        updated, failed = await self._sync_all(interaction.guild)
        await interaction.followup.send(
            f"Synkronisering færdig: **{updated}** opdateret, **{failed}** fejlede.",
            ephemeral=True,
        )

    @app_commands.command(name="unlink", description="Fjern linket til din The Finals konto")
    async def unlink(self, interaction: discord.Interaction) -> None:
        db = interaction.client.database
        removed = await db.unlink_account(interaction.user.id, interaction.guild.id)
        if removed:
            await interaction.response.send_message("Din konto er nu unlinket.", ephemeral=True)
        else:
            await interaction.response.send_message("Du har ingen linket konto.", ephemeral=True)

    @tasks.loop(hours=6)
    async def auto_sync_ranks(self) -> None:
        for guild in self.bot.guilds:
            await self._sync_all(guild)

    @auto_sync_ranks.before_loop
    async def before_auto_sync(self) -> None:
        await self.bot.wait_until_ready()

    async def _sync_all(self, guild: discord.Guild) -> tuple[int, int]:
        db = self.bot.database
        accounts = await db.get_all_linked_accounts(guild.id)
        role_map = await ensure_rank_roles(guild)
        updated = 0
        failed = 0

        async with aiohttp.ClientSession() as session:
            for user_id_str, ingame_name in accounts:
                member = guild.get_member(int(user_id_str))
                if not member:
                    continue
                try:
                    player_data = await fetch_player(session, ingame_name)
                    rank = resolve_rank(player_data)
                    await apply_rank(member, rank, role_map)
                    try:
                        await member.edit(nick=ingame_name, reason="Auto-sync af rang")
                    except discord.Forbidden:
                        pass
                    updated += 1
                except Exception:
                    failed += 1

        return updated, failed


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Link(bot))

import discord
from discord.ext import commands
from discord import app_commands
import logging
import io
from typing import Optional

import aiohttp
import bot.db.connection as connection
from bot.utils.checks import is_admin, is_team_leader_or_admin
from bot.utils.tournament_checks import (
    tournament_admin_only,
    tournament_in_registration,
    require_active_tournament,
    get_active_tournament,
    get_tournament_by_id,
    get_tournament_admin_log_channel,
    get_tournament_logo_storage_channel
)
from bot.utils.timezones import display_timezone_offset, normalize_timezone_offset
from bot.utils.discord_utils import fetch_player_link, player_link
from bot.utils.text_formatting import to_sans_serif_bold
from bot.utils.embeds import (
    success_embed, error_embed, admin_log_embed,
    account_info_embed, team_announce_embed, teams_list_embed, team_info_embed,
)
from bot.utils.autocomplete import team_autocomplete
from bot.config import (
    ADMIN_IDS,
    PARTICIPANT_ROLE_ID,
    ADMIN_LOG_CHANNEL_ID,
    APPROVE_ANNOUNCE_CHANNEL_ID,
    TEAM_CHANNEL_CATEGORY_ID,
    LOGO_STORAGE_CHANNEL_ID,
)

log = logging.getLogger(__name__)

class AnnounceTeamView(discord.ui.View):
    def __init__(self, cog: 'Teams', team_name: str):
        super().__init__(timeout=None)
        self.cog = cog
        self.team_name = team_name

    @discord.ui.button(label="Announce Team", style=discord.ButtonStyle.primary, custom_id="dynamic_announce_btn")
    async def announce_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id not in ADMIN_IDS:
            await interaction.response.send_message("Only admins can use this button.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        button.disabled = True
        await interaction.message.edit(view=self)

        await self.cog.process_team_announcement(interaction, self.team_name)


class ApproveTeamView(discord.ui.View):
    def __init__(self, cog: 'Teams', team_name: str):
        super().__init__(timeout=None)
        self.cog = cog
        self.team_name = team_name

    @discord.ui.button(label="Approve Team", style=discord.ButtonStyle.success, custom_id="dynamic_approve_btn")
    async def approve_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id not in ADMIN_IDS:
            await interaction.response.send_message("Only admins can use this button.", ephemeral=True)
            return
            
        await interaction.response.defer(ephemeral=True)
        button.disabled = True
        await interaction.message.edit(view=self)
        
        await self.cog.process_team_approval(interaction, self.team_name)

class Teams(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="create-team", description="Register a new team for the tournament.")
    @tournament_in_registration()
    async def create_team(
        self,
        interaction: discord.Interaction,
        name: str,
        member1: discord.Member,
        member2: discord.Member,
        member3: discord.Member,
        member4: Optional[discord.Member] = None,
        member5: Optional[discord.Member] = None
    ):
        await interaction.response.defer(ephemeral=True)
        
        # Get tournament in registration
        async with connection.pool.acquire() as conn:
            tournament = await conn.fetchrow(
                "SELECT * FROM tournaments WHERE status = 'registration' LIMIT 1"
            )
        
        if not tournament:
            await interaction.followup.send(embed=error_embed("No Tournament", "There is no tournament accepting registrations."))
            return
        
        members = [m for m in [member1, member2, member3, member4, member5] if m is not None]
        
        # Check uniqueness of members
        if len(set(m.id for m in members)) != len(members):
            await interaction.followup.send(embed=error_embed("Duplicate Members", "You provided the same member multiple times."))
            return
        
        # Validate member count matches tournament's enabled districts
        enabled_districts = tournament['enabled_districts'] or [0, 1, 2, 3, 4, 5, 6, 7, 8]
        max_members = len(enabled_districts)
        if len(members) > max_members:
            await interaction.followup.send(
                embed=error_embed(
                    "Too Many Members",
                    f"This tournament only has {max_members} enabled districts. Maximum {max_members} members allowed."
                )
            )
            return

        async with connection.pool.acquire() as conn:
            # Check if name exists in THIS tournament
            existing_team = await conn.fetchrow(
                "SELECT id FROM teams WHERE name = $1 AND tournament_id = $2",
                name, tournament['id']
            )
            if existing_team:
                await interaction.followup.send(embed=error_embed("Team Exists", f"The team name '{name}' is already taken in this tournament."))
                return

            # Check if any member is already in an approved team IN THIS TOURNAMENT
            member_ids = [m.id for m in members]
            in_team_records = await conn.fetch(
                """
                SELECT tm.user_id, t.name 
                FROM team_members tm
                JOIN teams t ON tm.team_id = t.id
                WHERE tm.user_id = ANY($1::bigint[]) 
                  AND t.is_approved = TRUE
                  AND t.tournament_id = $2
                """,
                member_ids, tournament['id']
            )
            if in_team_records:
                taken_users = ", ".join([
                    f"{await fetch_player_link(self.bot, r['user_id'], interaction.guild)} ({r['name']})"
                    for r in in_team_records
                ])
                await interaction.followup.send(embed=error_embed("Members Already in Teams", f"The following members are already in approved teams: {taken_users}"))
                return
                
            try:
                # Create Discord Role with tournament initials prefix
                guild = interaction.guild
                role_name = f"{tournament['initials']}-{name}"
                team_role = await guild.create_role(name=role_name, reason=f"Team creation for {name} in {tournament['name']}")
                
                # Assign Tournament Participant Role and Team Role
                participant_role = guild.get_role(tournament['participant_role_id']) if tournament['participant_role_id'] else None
                for member in members:
                    roles_to_add = [team_role]
                    if participant_role and participant_role not in member.roles:
                        roles_to_add.append(participant_role)
                    try:
                        await member.add_roles(*roles_to_add)
                    except discord.Forbidden:
                        log.warning(f"Failed to add roles to {member.name}")

                # DB Insertion
                async with conn.transaction():
                    team_id = await conn.fetchval(
                        "INSERT INTO teams (name, team_role_id, tournament_id) VALUES ($1, $2, $3) RETURNING id",
                        name, team_role.id, tournament['id']
                    )
                    
                    # Insert members
                    member_records = []
                    for i, m in enumerate(members):
                        role = "leader" if i == 0 else "member"
                        member_records.append((team_id, m.id, role, '+00:00'))
                        
                    await conn.copy_records_to_table(
                        'team_members',
                        columns=['team_id', 'user_id', 'role', 'timezone_offset'],
                        records=member_records
                    )

                # Send Admin Log to tournament's admin log channel
                admin_log_channel_id = tournament.get('admin_log_channel_id') or ADMIN_LOG_CHANNEL_ID
                if admin_log_channel_id:
                    log_channel = guild.get_channel(admin_log_channel_id)
                    if log_channel:
                        member_tags = ", ".join([player_link(m.id, m.display_name) for m in members])
                        embed = admin_log_embed(
                            "New Team Registered",
                            f"**Tournament:** {tournament['name']} (`{tournament['initials']}`)\n"
                            f"**Team Name:** {name}\n**Leader:** {player_link(member1.id, member1.display_name)}\n**Total Members:** {len(members)}\n**Members:** {member_tags}"
                        )
                        await log_channel.send(embed=embed, view=ApproveTeamView(self, name))

                await interaction.followup.send(
                    embed=success_embed(
                        "Team Created",
                        f"Team '{name}' has been created successfully for **{tournament['name']}**.\n\nWait for a tournament admin to approve it."
                    )
                )
                
            except Exception as e:
                log.error(f"Error creating team: {e}")
                await interaction.followup.send(embed=error_embed("Error", "An unexpected error occurred while creating the team."))

    @app_commands.command(name="add-logo", description="Upload a logo for your team (Team Leader only).")
    @is_team_leader_or_admin()
    async def add_logo(self, interaction: discord.Interaction, logo: discord.Attachment):
        await interaction.response.defer(ephemeral=True)
        
        if not logo.content_type or not logo.content_type.startswith("image/"):
            await interaction.followup.send(embed=error_embed("Invalid File", "Please upload a valid image file."))
            return

        async with connection.pool.acquire() as conn:
            # Find the user's team
            record = await conn.fetchrow(
                """
                SELECT t.id, t.name, t.tournament_id
                FROM teams t 
                JOIN team_members tm ON t.id = tm.team_id 
                WHERE tm.user_id = $1 AND tm.role IN ('leader', 'sudo')
                """,
                interaction.user.id
            )
            
            if not record:
                await interaction.followup.send(embed=error_embed("Not Found", "Could not find a team where you are a leader."))
                return
                
            team_id = record['id']
            team_name = record['name']
            tournament_id = record['tournament_id']
            
            # Check if replacing old logo
            old_logo = await conn.fetchval("SELECT logo_url FROM teams WHERE id = $1", team_id)
            was_replaced = old_logo is not None

            # Download image bytes and re-upload to storage channel for a permanent URL
            permanent_url = logo.url  # fallback if storage channel isn't configured
            storage_channel = await get_tournament_logo_storage_channel(tournament_id, interaction.guild)
            if storage_channel:
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.get(logo.url) as resp:
                            if resp.status == 200:
                                image_bytes = await resp.read()
                    ext = logo.filename.rsplit(".", 1)[-1] if "." in logo.filename else "png"
                    filename = f"{team_name.lower().replace(' ', '_')}_logo.{ext}"
                    stored_msg = await storage_channel.send(
                        file=discord.File(io.BytesIO(image_bytes), filename=filename)
                    )
                    permanent_url = stored_msg.attachments[0].url
                except Exception as e:
                    log.warning(f"Failed to store logo in storage channel: {e}")

            await conn.execute("UPDATE teams SET logo_url = $1 WHERE id = $2", permanent_url, team_id)

            # Send Admin Log to tournament-specific channel
            log_channel = await get_tournament_admin_log_channel(tournament_id, interaction.guild)
            if log_channel:
                action = "Logo Updated" if was_replaced else "Team Logo Uploaded"
                embed = admin_log_embed(action, f"Team: **{team_name}**")
                embed.set_image(url=logo.url)
                view = AnnounceTeamView(self, team_name)
                await log_channel.send(embed=embed, view=view)

            msg = "Logo Updated" if was_replaced else "Logo Added"
            await interaction.followup.send(embed=success_embed(msg, "Your team logo has been updated successfully."))

    @app_commands.command(name="admin-add-logo", description="Upload or replace a logo for any approved team (Tournament Admin only).")
    @app_commands.autocomplete(team_name=team_autocomplete)
    @tournament_admin_only()
    async def admin_add_logo(self, interaction: discord.Interaction, team_name: str, logo: discord.Attachment, announce_message_id: Optional[str] = None):
        await interaction.response.defer(ephemeral=True)

        if not logo.content_type or not logo.content_type.startswith("image/"):
            await interaction.followup.send(embed=error_embed("Invalid File", "Please upload a valid image file."))
            return

        async with connection.pool.acquire() as conn:
            record = await conn.fetchrow("SELECT id, name, logo_url, tournament_id FROM teams WHERE name = $1", team_name)
            if not record:
                await interaction.followup.send(embed=error_embed("Not Found", f"Team '{team_name}' does not exist."))
                return

            team_id = record['id']
            was_replaced = record['logo_url'] is not None
            tournament_id = record['tournament_id']

            # Re-upload to tournament storage channel for a permanent URL
            permanent_url = logo.url
            storage_channel = await get_tournament_logo_storage_channel(tournament_id, interaction.guild)
            if storage_channel:
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.get(logo.url) as resp:
                            if resp.status == 200:
                                image_bytes = await resp.read()
                    ext = logo.filename.rsplit(".", 1)[-1] if "." in logo.filename else "png"
                    filename = f"{team_name.lower().replace(' ', '_')}_logo.{ext}"
                    stored_msg = await storage_channel.send(
                        file=discord.File(io.BytesIO(image_bytes), filename=filename)
                    )
                    permanent_url = stored_msg.attachments[0].url
                except Exception as e:
                    log.warning(f"Failed to store logo in storage channel: {e}")

            await conn.execute("UPDATE teams SET logo_url = $1 WHERE id = $2", permanent_url, team_id)

            # Send Admin Log to tournament-specific channel
            log_channel = await get_tournament_admin_log_channel(tournament_id, interaction.guild)
            if log_channel:
                action = "Logo Updated (Admin)" if was_replaced else "Team Logo Uploaded (Admin)"
                embed = admin_log_embed(action, f"Team: **{team_name}**\nSet by: {player_link(interaction.user.id, interaction.user.display_name)}")
                embed.set_image(url=permanent_url)
                view = AnnounceTeamView(self, team_name)
                await log_channel.send(embed=embed, view=view)

        msg = "Logo Updated" if was_replaced else "Logo Added"
        await interaction.followup.send(embed=success_embed(msg, f"Logo for **{team_name}** has been updated successfully."))

        # Edit the announce message if provided
        if announce_message_id:
            await self._update_announce_message(interaction, team_name, announce_message_id)

    @app_commands.command(name="approve-team", description="Approve a team and create their private channel (Tournament Admin only).")
    @app_commands.autocomplete(team_name=team_autocomplete)
    @tournament_admin_only()
    async def approve_team(self, interaction: discord.Interaction, team_name: str):
        await interaction.response.defer(ephemeral=True)
        await self.process_team_approval(interaction, team_name)

    async def process_team_approval(self, interaction: discord.Interaction, team_name: str):
        # Get tournament in registration or active status
        async with connection.pool.acquire() as conn:
            tournament = await conn.fetchrow(
                "SELECT * FROM tournaments WHERE status IN ('registration', 'active') ORDER BY CASE WHEN status = 'registration' THEN 1 ELSE 2 END LIMIT 1"
            )
        
        if not tournament:
            await interaction.followup.send(embed=error_embed("No Active Tournament", "There is no tournament accepting teams."))
            return
        
        async with connection.pool.acquire() as conn:
            team = await conn.fetchrow(
                "SELECT * FROM teams WHERE name = $1 AND tournament_id = $2",
                team_name, tournament['id']
            )
            
            if not team:
                await interaction.followup.send(embed=error_embed("Not Found", f"Team '{team_name}' does not exist."))
                return
                
            if team['is_approved']:
                await interaction.followup.send(embed=error_embed("Already Approved", f"Team '{team_name}' is already approved."))
                return
                
            guild = interaction.guild
            
            try:
                # Create private channel in tournament's category
                category = guild.get_channel(tournament['team_channel_category_id']) if tournament['team_channel_category_id'] else None
                if not category:
                    # Fallback to old config if tournament doesn't have category set
                    category = guild.get_channel(TEAM_CHANNEL_CATEGORY_ID)
                
                team_role = guild.get_role(team['team_role_id'])
                
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(read_messages=False),
                }
                
                if team_role:
                    overwrites[team_role] = discord.PermissionOverwrite(read_messages=True,
                                                          send_messages=True,
                                                          read_message_history=True,
                                                          add_reactions=True,
                                                          attach_files=True,
                                                          use_application_commands=True,
                                                          embed_links=True,
                                                          external_emojis=True,
                                                          external_stickers=True)
                    
                # Use sans-serif bold Unicode characters for channel name
                channel_name = to_sans_serif_bold(team_name.replace(' ', '-'))
                channel = await guild.create_text_channel(
                    name=channel_name,
                    category=category,
                    overwrites=overwrites
                )
                
                # Update database
                await conn.execute(
                    "UPDATE teams SET is_approved = TRUE, channel_id = $1 WHERE id = $2",
                    channel.id, team['id']
                )
                
                # Fetch members to tag them
                members = await conn.fetch("SELECT user_id FROM team_members WHERE team_id = $1", team['id'])
                member_tags = " ".join([f"<@{m['user_id']}>" for m in members])

                # Welcome message in team channel
                await channel.send(
                    f"{member_tags}\nThanks for participating in the tournament! You can use this as your team channel."
                )

                # Account info — pinned message
                pinned_msg = await channel.send(embed=account_info_embed())
                await pinned_msg.pin()

                await interaction.followup.send(embed=success_embed("Team Approved", f"Team '{team_name}' approved and channel {channel.mention} created."))
                
            except Exception as e:
                log.error(f"Error approving team: {e}")
                await interaction.followup.send(embed=error_embed("Error", "An unexpected error occurred while approving the team."))

    @app_commands.command(name="announce-team", description="Announce an approved team in the announcements channel (Tournament Admin only).")
    @app_commands.autocomplete(team_name=team_autocomplete)
    @tournament_admin_only()
    async def announce_team(self, interaction: discord.Interaction, team_name: str):
        await interaction.response.defer(ephemeral=True)
        await self.process_team_announcement(interaction, team_name)

    async def process_team_announcement(self, interaction: discord.Interaction, team_name: str):
        async with connection.pool.acquire() as conn:
            team = await conn.fetchrow("SELECT * FROM teams WHERE name = $1", team_name)
            if not team:
                await interaction.followup.send(embed=error_embed("Not Found", f"Team '{team_name}' does not exist."))
                return
            if not team['is_approved']:
                await interaction.followup.send(embed=error_embed("Not Approved", f"Team '{team_name}' has not been approved yet."))
                return
            if not team['logo_url']:
                await interaction.followup.send(embed=error_embed("No Logo", f"Team '{team_name}' does not have a logo. Upload one with `/add-logo` first."))
                return

            members = await conn.fetch("SELECT user_id FROM team_members WHERE team_id = $1", team['id'])
            member_tags = " ".join([f"<@{m['user_id']}>" for m in members])
        
        # Get tournament-specific admin log channel (for announcements)
        from bot.utils.tournament_checks import get_tournament_admin_log_channel
        announce_channel = await get_tournament_admin_log_channel(team['tournament_id'], interaction.guild)
        
        # Fallback to global announcement channel if tournament doesn't have one
        if not announce_channel and APPROVE_ANNOUNCE_CHANNEL_ID:
            announce_channel = interaction.guild.get_channel(APPROVE_ANNOUNCE_CHANNEL_ID)
        
        if not announce_channel:
            await interaction.followup.send(embed=error_embed("No Channel", "Announcement channel is not configured."))
            return

        await announce_channel.send(content=member_tags, embed=team_announce_embed(team_name, team['logo_url']))

        await interaction.followup.send(embed=success_embed("Announced", f"Team '{team_name}' has been announced."))

    @app_commands.command(name="refresh-all-announcements", description="Refresh logo URLs in all team announcement embeds (Admin only).")
    @is_admin()
    async def refresh_all_announcements(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        if not APPROVE_ANNOUNCE_CHANNEL_ID:
            await interaction.followup.send(embed=error_embed("No Channel", "Announcement channel is not configured."))
            return

        announce_channel = interaction.guild.get_channel(APPROVE_ANNOUNCE_CHANNEL_ID)
        if not announce_channel:
            await interaction.followup.send(embed=error_embed("Not Found", "Could not find the announcement channel."))
            return

        async with connection.pool.acquire() as conn:
            # Count approved teams to know how many messages to fetch
            team_count = await conn.fetchval("SELECT COUNT(*) FROM teams WHERE is_approved = TRUE")
            if team_count == 0:
                await interaction.followup.send(embed=error_embed("No Teams", "No approved teams found."))
                return

            # Fetch recent messages (limit to team_count or 100, whichever is less)
            limit = min(2*team_count, 100)
            try:
                messages = [msg async for msg in announce_channel.history(limit=limit)]
            except discord.HTTPException as e:
                await interaction.followup.send(embed=error_embed("Error", f"Failed to fetch messages: {e}"))
                return

            # Filter to messages sent by the bot with embeds
            bot_messages = [msg for msg in messages if msg.author.id == interaction.guild.me.id and msg.embeds]

            updated_count = 0
            failed = []

            for msg in bot_messages:
                embed = msg.embeds[0]
                # Extract team name from title: "Welcome {team_name} to Anshu's Invitational 3!"
                if not embed.title or not embed.title.startswith("Welcome "):
                    continue
                try:
                    team_name = embed.title.replace("Welcome ", "").replace(" to Anshu's Invitational 3!", "")
                except:
                    continue

                # Fetch logo URL from DB
                logo_url = await conn.fetchval("SELECT logo_url FROM teams WHERE name = $1 AND is_approved = TRUE", team_name)
                if not logo_url:
                    failed.append(f"{team_name} (no logo in DB)")
                    continue

                # Update embed image URL (keep everything else the same)
                new_embed = discord.Embed.from_dict(embed.to_dict())
                new_embed.set_image(url=logo_url)

                try:
                    await msg.edit(embed=new_embed)
                    updated_count += 1
                except discord.HTTPException as e:
                    failed.append(f"{team_name} ({e})")
                    log.error(f"Failed to update announcement for {team_name}: {e}")

        result_msg = f"✅ Refreshed {updated_count} logo(s)."
        if failed:
            result_msg += f"\n\n❌ Failed:\n" + "\n".join([f"• {f}" for f in failed])

        await interaction.followup.send(embed=success_embed("Logos Refreshed", result_msg))

    @app_commands.command(name="delete-team", description="Delete a team and its roles completely (Tournament Admin only).")
    @app_commands.autocomplete(team_name=team_autocomplete)
    @tournament_admin_only()
    async def delete_team(self, interaction: discord.Interaction, team_name: str):
        await interaction.response.defer(ephemeral=True)
        
        # Get active tournament
        tournament = await get_active_tournament()
        if not tournament:
            await interaction.followup.send(embed=error_embed("No Active Tournament", "There is no active tournament."))
            return
        
        async with connection.pool.acquire() as conn:
            team = await conn.fetchrow(
                "SELECT * FROM teams WHERE name = $1 AND tournament_id = $2", 
                team_name, tournament['id']
            )
            
            if not team:
                await interaction.followup.send(embed=error_embed("Not Found", f"Team '{team_name}' does not exist in this tournament."))
                return

            guild = interaction.guild
            
            member_rows = await conn.fetch("SELECT user_id FROM team_members WHERE team_id = $1", team['id'])
            member_ids = [row['user_id'] for row in member_rows]
            participant_role = guild.get_role(tournament['participant_role_id']) if tournament['participant_role_id'] else None

            # Delete team channel if exists
            if team['channel_id']:
                channel = guild.get_channel(team['channel_id'])
                if channel:
                    try:
                        await channel.delete(reason=f"Team {team_name} deleted")
                    except discord.HTTPException:
                        log.warning(f"Failed to delete channel for team {team_name}")

            # Remove team role
            team_role = guild.get_role(team['team_role_id'])
            if team_role:
                try:
                    await team_role.delete(reason=f"Team {team_name} deleted")
                except discord.HTTPException:
                    log.warning(f"Failed to delete role for team {team_name}")

            # DB Deletion (Cascade handles team_members)
            await conn.execute("DELETE FROM teams WHERE id = $1", team['id'])

            # Remove participant role from members who are no longer on any team IN THIS TOURNAMENT
            if participant_role:
                for user_id in member_ids:
                    still_on_team = await conn.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM team_members tm JOIN teams t ON tm.team_id = t.id WHERE tm.user_id = $1 AND t.tournament_id = $2)",
                        user_id, tournament['id']
                    )
                    if not still_on_team:
                        member = guild.get_member(user_id)
                        if member and participant_role in member.roles:
                            try:
                                await member.remove_roles(participant_role)
                            except discord.HTTPException:
                                log.warning(f"Failed to remove participant role from {member.display_name}")

            await interaction.followup.send(embed=success_embed("Team Deleted", f"Team '{team_name}' has been deleted completely."))

    @app_commands.command(name="edit-team", description="Change a team's name or its entire roster (Tournament Admin only).")
    @app_commands.autocomplete(team_name=team_autocomplete)
    @tournament_admin_only()
    async def edit_team(
        self,
        interaction: discord.Interaction,
        team_name: str,
        new_name: Optional[str] = None,
        member1: Optional[discord.Member] = None,
        member2: Optional[discord.Member] = None,
        member3: Optional[discord.Member] = None,
        member4: Optional[discord.Member] = None,
        member5: Optional[discord.Member] = None,
        announce_message_id: Optional[str] = None,
    ):
        await interaction.response.defer(ephemeral=True)
        
        async with connection.pool.acquire() as conn:
            team = await conn.fetchrow("SELECT * FROM teams WHERE name = $1", team_name)
            if not team:
                await interaction.followup.send(embed=error_embed("Not Found", f"Team '{team_name}' does not exist."))
                return

            guild = interaction.guild
            team_id = team['id']
            
            # Handle name change
            if new_name and new_name != team_name:
                existing = await conn.fetchrow("SELECT id FROM teams WHERE name = $1", new_name)
                if existing:
                    await interaction.followup.send(embed=error_embed("Name Taken", f"The name '{new_name}' is already taken."))
                    return
                
                await conn.execute("UPDATE teams SET name = $1 WHERE id = $2", new_name, team_id)
                
                # Update role and channel names
                team_role = guild.get_role(team['team_role_id'])
                if team_role:
                    try:
                        await team_role.edit(name=new_name)
                    except discord.HTTPException:
                        pass
                    
                if team['is_approved'] and team['channel_id']:
                    channel = guild.get_channel(team['channel_id'])
                    if channel:
                        try:
                            await channel.edit(name=to_sans_serif_bold(new_name.replace(' ', '-')))
                        except discord.HTTPException:
                            pass
                        
                final_name = new_name
            else:
                final_name = team_name

            # Handle roster change
            members = [m for m in [member1, member2, member3, member4, member5] if m is not None]
            if members:
                if len(members) < 3:
                    await interaction.followup.send(embed=error_embed("Too Few Members", "A team must have at least 3 members."))
                    return
                    
                if len(set(m.id for m in members)) != len(members):
                    await interaction.followup.send(embed=error_embed("Duplicate Members", "You provided the same member multiple times."))
                    return
                    
                # Check if members are in other approved teams
                member_ids = [m.id for m in members]
                in_team_records = await conn.fetch(
                    """
                    SELECT tm.user_id, t.name 
                    FROM team_members tm
                    JOIN teams t ON tm.team_id = t.id
                    WHERE tm.user_id = ANY($1::bigint[]) AND t.is_approved = TRUE AND t.id != $2
                    """,
                    member_ids, team_id
                )
                if in_team_records:
                    taken_users = ", ".join([
                        f"{await fetch_player_link(self.bot, r['user_id'], interaction.guild)} ({r['name']})"
                        for r in in_team_records
                    ])
                    await interaction.followup.send(embed=error_embed("Members Already in Teams", f"The following members are already in other approved teams: {taken_users}"))
                    return

                # Fetch old members to remove roles
                old_member_records = await conn.fetch("SELECT user_id FROM team_members WHERE team_id = $1", team_id)
                old_member_ids = {r['user_id'] for r in old_member_records}
                new_member_ids = {m.id for m in members}
                leaving_member_ids = old_member_ids - new_member_ids  # only members being removed

                team_role = guild.get_role(team['team_role_id'])
                participant_role = guild.get_role(PARTICIPANT_ROLE_ID)

                # Remove team role (and participant role) only from members who are leaving
                for old_id in leaving_member_ids:
                    member = guild.get_member(old_id)
                    if member and team_role:
                        try:
                            await member.remove_roles(team_role)
                        except discord.HTTPException:
                            pass

                # Clear old members in DB
                async with conn.transaction():
                    await conn.execute("DELETE FROM team_members WHERE team_id = $1", team_id)
                    
                    # Insert new members
                    member_records = []
                    for i, m in enumerate(members):
                        role = "leader" if i == 0 else "member"
                        member_records.append((team_id, m.id, role, '+00:00'))
                        
                    await conn.copy_records_to_table(
                        'team_members',
                        columns=['team_id', 'user_id', 'role', 'timezone_offset'],
                        records=member_records
                    )

                # Remove participant role from leavers who are no longer on any team
                if participant_role:
                    for old_id in leaving_member_ids:
                        still_on_team = await conn.fetchval(
                            "SELECT EXISTS(SELECT 1 FROM team_members WHERE user_id = $1)",
                            old_id
                        )
                        if not still_on_team:
                            member = guild.get_member(old_id)
                            if member and participant_role in member.roles:
                                try:
                                    await member.remove_roles(participant_role)
                                except discord.HTTPException:
                                    pass
                    
                # Add roles to new members
                for member in members:
                    roles_to_add = []
                    if team_role and team_role not in member.roles:
                        roles_to_add.append(team_role)
                    if participant_role and participant_role not in member.roles:
                        roles_to_add.append(participant_role)
                    if roles_to_add:
                        try:
                            await member.add_roles(*roles_to_add)
                        except discord.HTTPException:
                            pass

            await interaction.followup.send(embed=success_embed("Team Edited", f"Team '{final_name}' has been successfully updated."))

        # Edit the announce message if provided
        if announce_message_id:
            await self._update_announce_message(interaction, final_name, announce_message_id)

    async def _update_announce_message(self, interaction: discord.Interaction, team_name: str, message_id_str: str):
        """Fetch the announce channel message and update its embed + member pings to reflect current team data."""
        if not APPROVE_ANNOUNCE_CHANNEL_ID:
            await interaction.followup.send(embed=error_embed("No Channel", "Announcement channel is not configured."), ephemeral=True)
            return

        announce_channel = interaction.guild.get_channel(APPROVE_ANNOUNCE_CHANNEL_ID)
        if not announce_channel:
            await interaction.followup.send(embed=error_embed("Not Found", "Could not find the announcement channel."), ephemeral=True)
            return

        try:
            message_id = int(message_id_str)
        except ValueError:
            await interaction.followup.send(embed=error_embed("Invalid ID", "Message ID must be a number."), ephemeral=True)
            return

        try:
            msg = await announce_channel.fetch_message(message_id)
        except discord.NotFound:
            await interaction.followup.send(embed=error_embed("Not Found", f"Could not find message `{message_id}` in the announcement channel."), ephemeral=True)
            return
        except discord.HTTPException as e:
            await interaction.followup.send(embed=error_embed("Error", f"Failed to fetch message: {e}"), ephemeral=True)
            return

        # Only edit messages sent by this bot
        if msg.author.id != interaction.guild.me.id:
            await interaction.followup.send(embed=error_embed("Not My Message", "That message was not sent by this bot and cannot be edited."), ephemeral=True)
            return

        # Fetch fresh team data from DB
        async with connection.pool.acquire() as conn:
            team = await conn.fetchrow("SELECT * FROM teams WHERE name = $1", team_name)
            if not team or not team['logo_url']:
                await interaction.followup.send(embed=error_embed("Missing Data", f"Team '{team_name}' has no logo — cannot update the announcement."), ephemeral=True)
                return
            member_rows = await conn.fetch("SELECT user_id FROM team_members WHERE team_id = $1", team['id'])

        member_tags = " ".join([f"<@{m['user_id']}>" for m in member_rows])
        new_embed = team_announce_embed(team_name, team['logo_url'])

        try:
            await msg.edit(content=member_tags, embed=new_embed)
            await interaction.followup.send(embed=success_embed("Announcement Updated", f"The announcement for **{team_name}** has been updated."), ephemeral=True)
        except discord.HTTPException as e:
            log.error(f"Failed to edit announce message: {e}")
            await interaction.followup.send(embed=error_embed("Error", f"Failed to edit the message: {e}"), ephemeral=True)

    @app_commands.command(name="set-coleader", description="Give a team member co-leader permissions (Admin only).")
    @app_commands.autocomplete(team_name=team_autocomplete)
    @is_admin()
    async def set_sudo_leader(self, interaction: discord.Interaction, team_name: str, member: discord.Member):
        try:
            await interaction.response.defer(ephemeral=True)
        except discord.errors.NotFound:
            return  # Interaction expired
        
        try:
            async with connection.pool.acquire() as conn:
                team = await conn.fetchrow("SELECT id FROM teams WHERE name = $1", team_name)
                if not team:
                    await interaction.followup.send(embed=error_embed("Not Found", f"Team '{team_name}' does not exist."))
                    return
                    
                record = await conn.fetchrow("SELECT role FROM team_members WHERE team_id = $1 AND user_id = $2", team['id'], member.id)
                if not record:
                    await interaction.followup.send(embed=error_embed("Not In Team", f"{player_link(member.id, member.display_name)} is not a member of '{team_name}'."))
                    return
                    
                if record['role'] == 'leader':
                    await interaction.followup.send(embed=error_embed("Already Leader", f"{player_link(member.id, member.display_name)} is already the primary leader."))
                    return
                    
                if record['role'] == 'sudo':
                    await interaction.followup.send(embed=error_embed("Already Sudo", f"{player_link(member.id, member.display_name)} is already a sudo leader."))
                    return
                    
                await conn.execute("UPDATE team_members SET role = 'sudo' WHERE team_id = $1 AND user_id = $2", team['id'], member.id)
                await interaction.followup.send(embed=success_embed("Sudo Leader Set", f"{player_link(member.id, member.display_name)} has been granted sudo leader permissions for '{team_name}'."))
        except Exception as e:
            log.error(f"Error in set-coleader command: {e}")
            try:
                await interaction.followup.send(embed=error_embed("Error", "An unexpected error occurred. Please try again."))
            except:
                pass

    @app_commands.command(name="set-player-timezone", description="Set a player's timezone offset (Team Leader/Co-Leader or Admin only).")
    @app_commands.describe(
        player="The player whose timezone will be stored",
        timezone="UTC offset like +05:30, -04:00, or +00:00",
    )
    @is_team_leader_or_admin()
    async def set_player_timezone(self, interaction: discord.Interaction, player: discord.Member, timezone: str):
        await interaction.response.defer(ephemeral=True)

        try:
            normalized_timezone = normalize_timezone_offset(timezone)
        except ValueError as exc:
            await interaction.followup.send(embed=error_embed("Invalid Timezone", str(exc)))
            return

        async with connection.pool.acquire() as conn:
            target_team = await conn.fetchrow(
                """
                SELECT t.id, t.name
                FROM team_members tm
                JOIN teams t ON tm.team_id = t.id
                WHERE tm.user_id = $1
                ORDER BY tm.id ASC
                LIMIT 1
                """,
                player.id,
            )
            if not target_team:
                await interaction.followup.send(embed=error_embed("Not In Team", f"{player.mention} is not in a team."))
                return

            if interaction.user.id not in ADMIN_IDS:
                caller_team = await conn.fetchrow(
                    """
                    SELECT t.id
                    FROM team_members tm
                    JOIN teams t ON tm.team_id = t.id
                    WHERE tm.user_id = $1 AND tm.role IN ('leader', 'sudo')
                    ORDER BY tm.id ASC
                    LIMIT 1
                    """,
                    interaction.user.id,
                )
                if not caller_team:
                    await interaction.followup.send(embed=error_embed("Not Allowed", "You must be a team leader or co-leader to set timezones for your team."))
                    return

                if caller_team['id'] != target_team['id']:
                    await interaction.followup.send(embed=error_embed("Wrong Team", f"{player.mention} is not on your team."))
                    return

            await conn.execute(
                "UPDATE team_members SET timezone_offset = $1 WHERE team_id = $2 AND user_id = $3",
                normalized_timezone,
                target_team['id'],
                player.id,
            )

        await interaction.followup.send(
            embed=success_embed(
                "Timezone Set",
                f"{player.mention} in **{target_team['name']}** is now set to **{display_timezone_offset(normalized_timezone)}**.",
            )
        )

    @app_commands.command(name="teams-list", description="View all approved teams.")
    async def teams_list(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=False)

        async with connection.pool.acquire() as conn:
            teams = await conn.fetch(
                "SELECT id, name, created_at FROM teams WHERE is_approved = TRUE ORDER BY name ASC"
            )

        if not teams:
            await interaction.followup.send(embed=error_embed("No Teams", "No approved teams found."))
            return

        await interaction.followup.send(embed=teams_list_embed(teams))

    @app_commands.command(name="team-info", description="View detailed information about a team.")
    @app_commands.autocomplete(team_name=team_autocomplete)
    async def team_info(self, interaction: discord.Interaction, team_name: str):
        await interaction.response.defer(ephemeral=False)

        async with connection.pool.acquire() as conn:
            team = await conn.fetchrow(
                "SELECT * FROM teams WHERE name = $1",
                team_name
            )
            if not team:
                await interaction.followup.send(embed=error_embed("Not Found", f"Team '{team_name}' does not exist."))
                return

            members = await conn.fetch(
                """SELECT tm.user_id, tm.role 
                FROM team_members tm 
                WHERE tm.team_id = $1 
                ORDER BY 
                    CASE tm.role 
                        WHEN 'leader' THEN 1 
                        WHEN 'sudo' THEN 2 
                        ELSE 3 
                    END, 
                    tm.user_id""",
                team['id']
            )

            # Get active/scheduled/pending matches
            active_matches = await conn.fetch(
                """SELECT m.id, m.team1_id, m.team2_id, t1.name AS t1, t2.name AS t2, m.status, m.scheduled_time
                FROM matches m
                JOIN teams t1 ON m.team1_id = t1.id
                JOIN teams t2 ON m.team2_id = t2.id
                WHERE (m.team1_id = $1 OR m.team2_id = $1) 
                AND m.status IN ('pending', 'scheduled', 'active')
                ORDER BY m.id DESC""",
                team['id']
            )

            # Get completed matches
            completed_matches = await conn.fetch(
                """SELECT m.id, m.team1_id, m.team2_id, t1.name AS t1, t2.name AS t2
                FROM matches m
                JOIN teams t1 ON m.team1_id = t1.id
                JOIN teams t2 ON m.team2_id = t2.id
                WHERE (m.team1_id = $1 OR m.team2_id = $1) 
                AND m.status = 'completed'
                ORDER BY m.id DESC""",
                team['id']
            )

            # Get scores for completed matches (while conn is still active)
            completed_match_scores = {}
            for match in completed_matches:
                scores = await conn.fetch(
                    """SELECT team_id, 
                       SUM(CASE WHEN is_overridden THEN override_stars ELSE current_stars END) as total_stars,
                       SUM(CASE WHEN is_overridden THEN override_percent ELSE current_percent END) as total_percent
                    FROM district_scores 
                    WHERE match_id = $1 AND team_id IN ($2, $3)
                    GROUP BY team_id""",
                    match['id'], match['team1_id'], match['team2_id']
                )
                completed_match_scores[match['id']] = {s['team_id']: (s['total_stars'], s['total_percent']) for s in scores}

        # Build member lines with real usernames
        member_lines = []
        for m in members:
            role_icon = "👑" if m['role'] == 'leader' else "⭐" if m['role'] == 'sudo' else "👤"
            role_text = "(Leader)" if m['role'] == 'leader' else "(Co-Leader)" if m['role'] == 'sudo' else ""
            plink = await fetch_player_link(self.bot, m['user_id'], interaction.guild)
            member_lines.append(f"{role_icon} {plink} {role_text}")

        embed = team_info_embed(team, member_lines, active_matches, completed_matches, completed_match_scores)
        await interaction.followup.send(embed=embed)

async def setup(bot: commands.Bot):
    await bot.add_cog(Teams(bot))

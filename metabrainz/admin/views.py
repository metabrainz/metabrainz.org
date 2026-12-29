from decimal import Decimal
from datetime import datetime, timezone
from flask import Response, jsonify, request, redirect, url_for, current_app
from flask_admin import expose
from flask_login import current_user
from markupsafe import Markup
from sqlalchemy import case, func, or_
from sqlalchemy.exc import IntegrityError

from metabrainz.admin import AdminIndexView, AdminBaseView, forms, AdminModelView
from metabrainz.admin.forms import UnverifyEmailForm, VerifyEmailForm, EditUsernameForm, ModerateUserForm, DeleteUserForm, \
    DeleteSupporterForm, ChangeEmailForm, ChangeSupporterTypeForm
from metabrainz.admin.forms import get_logo_storage_dir
from types import SimpleNamespace
from wtforms import SelectMultipleField, StringField, TextAreaField, validators
from wtforms.widgets import CheckboxInput, ListWidget

from metabrainz.oauth.forms import CustomURLValidator

from metabrainz.model import db
from metabrainz.model.oauth.client import (
    OAuth2Client,
    OAuth2ClientPrivilege,
    OAUTH2_CLIENT_PRIVILEGE_LABELS,
)
from metabrainz.model.oauth.scope import OAuth2Scope
from metabrainz.model.old_username import OldUsername
from metabrainz.model.domain_blacklist import DomainBlacklist
from metabrainz.model.supporter import Supporter, STATE_NAMES, STATE_PENDING, STATE_ACTIVE, STATE_REJECTED, STATE_WAITING, STATE_LIMITED, STATE_PRE_REVENUE, SUPPORTER_STATES
from metabrainz.model.token import Token
from metabrainz.model.token_log import TokenLog
from metabrainz.model.access_log import AccessLog
from metabrainz.db import payment as db_payment
from metabrainz import flash
from brainzutils import cache
from werkzeug.utils import secure_filename
import werkzeug.datastructures
import os.path
import logging
import time
import uuid
import json
import socket
from metabrainz.model.user import User
from metabrainz.model.webhook import EVENT_USER_DELETED, EVENT_USER_UPDATED
from metabrainz.user.email import send_verification_email

from metabrainz.utils import get_int_query_param


class SupporterManagementHomeView(AdminIndexView):
    """Home view for Supporter Management admin section"""

    @expose('/')
    def index(self):
        return self.render(
            'admin/supporter_home.html',
            pending_supporters=Supporter.get_all(state=STATE_PENDING),
            waiting_supporters=Supporter.get_all(state=STATE_WAITING),
        )


class UserManagementHomeView(AdminIndexView):
    """Home view for User Management admin section"""

    @expose('/')
    def index(self):
        return self.render(
            'admin/user_home.html',
        )


class MainAdminHomeView(AdminIndexView):
    """Main admin landing page"""

    @expose('/')
    def index(self):
        return self.render(
            'admin/admin_home.html',
        )


def _get_boolean_param(name):
    value = request.args.get(name)
    if value is None:
        return None
    if value.lower() == "true":
        return True
    return False


def _username_change_error(user, new_username, *, allow_unchanged=False):
    if allow_unchanged and new_username == user.name:
        return None

    existing_user = User.get(name=new_username)
    if existing_user is not None:
        if existing_user.id == user.id:
            return "Username is already set to this value."
        return "Username is already in use."

    if OldUsername.get(new_username) is not None:
        return "Username cannot be used."

    return None


def _apply_admin_email_change(user, form):
    """ Apply a ChangeEmailForm submission and fan out its side effects.

    The single implementation behind the change email action on both the user
    page and the supporter page, so the two cannot drift apart.

    Sharing an address between accounts is allowed, so a duplicate only earns a
    warning. An address the moderator did not vouch for gets a verification
    email, and only a change to the confirmed address is announced downstream:
    until the user follows that link the account's email is still the old one.

    Handles its own failures rather than raising, because the write is committed
    partway through: once that lands, nothing after it may report the change as
    having failed.
    """
    if user.deleted:
        flash.error("This account has been deleted, so its email cannot be changed.")
        return

    new_email = form.email.data.strip()
    others = User.get_others_using_email(new_email, exclude_user_id=user.id)
    # captured before the commit expires the instance and re-queries every attribute
    username = user.name

    old_email = user.email
    try:
        confirmed_email_changed = user.change_email(
            current_user,
            new_email,
            confirmed=form.confirmed.data,
            reason=(form.reason.data or "").strip(),
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        logging.exception("Error changing email for user %s:", user.id)
        flash.error("An error occurred while changing the email address.")
        return

    # past this point the change is durable, so every remaining failure is
    # reported as a follow up problem, never as the change not happening
    if form.confirmed.data:
        flash.success(f"Email for {username} changed to {new_email} and marked confirmed.")
    else:
        try:
            # its own template: the self service one closes by naming the IP the
            # request came from, which here would be the admin's, not the user's
            send_verification_email(
                user,
                "Please verify your email address",
                "email/user-email-address-verification-admin.txt",
            )
        except Exception:
            logging.exception("Error sending verification email to user %s:", user.id)
            flash.success(f"Email for {username} changed to {new_email}.")
            flash.error("The verification email could not be sent. Ask the user to request a new one.")
        else:
            flash.success(f"Email for {username} changed to {new_email}. A verification email has been sent.")

    if others:
        names = ", ".join(other.name for other in others)
        flash.warning(f"{new_email} is also used by {names}.")
        # a pending address cannot be verified while another account holds it
        # confirmed: users.verify_email rejects that before writing anything, so
        # the link just sent is a dead end
        if not form.confirmed.data and any(other.is_email_confirmed() for other in others):
            flash.error(
                f"{new_email} is already confirmed on another account, so the verification "
                f"link will not work. Tick 'Mark this address as confirmed' to set it anyway."
            )

    if confirmed_email_changed:
        try:
            user.emit_event(
                EVENT_USER_UPDATED,
                old={"email": old_email},
                new={"email": new_email},
                updated_at=user.last_updated.isoformat(),
            )
        except Exception:
            logging.exception("Error emitting the update event for user %s:", user.id)
            flash.error("The change was saved but downstream services could not be notified.")


def _get_state_param():
    """Return the supporter state filter, ignoring values that are not valid states."""
    state = request.args.get('state')
    return state if state in SUPPORTER_STATES else None


class SupportersView(AdminBaseView):

    @expose('/')
    def index(self):
        page = get_int_query_param('page', default=1)
        if page < 1:
            return redirect(url_for('.index'))
        limit = 20
        offset = (page - 1) * limit

        state = _get_state_param()
        search = request.args.get('search') or None

        is_commercial = _get_boolean_param("is_commercial")
        featured = _get_boolean_param("featured")

        standing_arg = request.args.get('standing')
        good_standing = None
        if standing_arg == 'good':
            good_standing = True
        elif standing_arg == 'bad':
            good_standing = False

        supporters, count = Supporter.get_all_with_filters(
            limit=limit,
            offset=offset,
            state=state,
            is_commercial=is_commercial,
            featured=featured,
            good_standing=good_standing,
            search=search
        )
        return self.render('admin/supporters/index.html',
                           supporters=supporters,
                           page=page,
                           limit=limit,
                           count=count,
                           state_names=STATE_NAMES)

    @expose('/<int:supporter_id>')
    def details(self, supporter_id):
        supporter = Supporter.get(id=supporter_id)
        active_tokens = Token.get_all(owner_id=supporter.id, is_active=True)
        target_type = "non-commercial" if supporter.is_commercial else "commercial"
        return self.render(
            'admin/supporters/details.html',
            supporter=supporter,
            active_tokens=active_tokens,
            state_names=STATE_NAMES,
            change_email_form=ChangeEmailForm(),
            change_supporter_type_form=ChangeSupporterTypeForm(target_type=target_type),
        )

    @expose('/<int:supporter_id>/change-type', methods=('POST',))
    def change_type(self, supporter_id):
        """Convert a supporter between commercial and non-commercial."""
        supporter = Supporter.get(id=supporter_id)
        if supporter is None:
            flash.error('Supporter not found.')
            return redirect(url_for('.index'))

        form = ChangeSupporterTypeForm()
        if not form.validate_on_submit():
            flash.error('Invalid supporter type change.')
            return redirect(url_for('.details', supporter_id=supporter_id))

        target_is_commercial = form.target_type.data == "commercial"
        if supporter.is_commercial == target_is_commercial:
            flash.info(
                f'{supporter.user.name} is already a '
                f'{"commercial" if target_is_commercial else "non-commercial"} supporter.'
            )
            return redirect(url_for('.details', supporter_id=supporter_id))

        supporter.update(is_commercial=target_is_commercial)
        new_type = "commercial" if target_is_commercial else "non-commercial"
        flash.success(f'{supporter.user.name} has been converted to a {new_type} supporter.')
        return redirect(url_for('.details', supporter_id=supporter_id))

    @expose('/<int:supporter_id>/change-email', methods=('POST',))
    def change_email(self, supporter_id):
        """ Change the email of the user who owns this supporter account.

        Defers to the same helper as the user page so both behave identically.
        """
        supporter = Supporter.get(id=supporter_id)
        if supporter is None:
            flash.error('Supporter not found.')
            return redirect(url_for('.index'))

        form = ChangeEmailForm()
        if not form.validate_on_submit():
            for errors in form.errors.values():
                for error in errors:
                    flash.error(error)
            return redirect(url_for('.details', supporter_id=supporter_id))

        # the helper reports its own failures: it commits partway through, so a
        # rollback out here could not undo the change anyway
        _apply_admin_email_change(supporter.user, form)
        return redirect(url_for('.details', supporter_id=supporter_id))

    @expose('/<int:supporter_id>/edit', methods=('GET', 'POST'))
    def edit(self, supporter_id):
        supporter = Supporter.get(id=supporter_id)

        form = forms.SupporterEditForm(defaults={
            'username': supporter.user.name,
            'contact_name': supporter.contact_name,
            'state': supporter.state,
            'is_commercial': supporter.is_commercial,
            'org_name': supporter.org_name,
            'org_desc': supporter.org_desc,
            'api_url': supporter.api_url,
            'address_street': supporter.address_street,
            'address_city': supporter.address_city,
            'address_state': supporter.address_state,
            'address_postcode': supporter.address_postcode,
            'address_country': supporter.address_country,
            'tier': supporter.tier_id,
            'amount_pledged': supporter.amount_pledged or 0,
            'featured': supporter.featured,
            'website_url': supporter.website_url,
            'logo_url': supporter.org_logo_url,
            'usage_desc': supporter.data_usage_desc,
            'good_standing': supporter.good_standing,
            'in_deadbeat_club': supporter.in_deadbeat_club,
        })

        if form.validate_on_submit():
            new_name = form.username.data.strip()
            username_error = _username_change_error(
                supporter.user,
                new_name,
                allow_unchanged=True,
            )
            if username_error is not None:
                form.username.errors.append(username_error)
                return self.render(
                    'admin/supporters/edit.html',
                    supporter=supporter,
                    form=form,
                )

            update_data = {
                'contact_name': form.contact_name.data,
                'is_commercial': form.is_commercial.data,
                'org_name': form.org_name.data,
                'org_desc': form.org_desc.data,
                'api_url': form.api_url.data,
                'address_street': form.address_street.data,
                'address_city': form.address_city.data,
                'address_state': form.address_state.data,
                'address_postcode': form.address_postcode.data,
                'address_country': form.address_country.data,
                'tier_id': int(form.tier.data) if form.tier.data != 'None' else None,
                'amount_pledged': form.amount_pledged.data,
                'featured': form.featured.data,
                'website_url': form.website_url.data,
                'org_logo_url': form.logo_url.data,
                'data_usage_desc': form.usage_desc.data,
                'good_standing': form.good_standing.data,
                'in_deadbeat_club': form.in_deadbeat_club.data,
            }
            if form.logo.data:
                extension = os.path.splitext(secure_filename(form.logo.data.filename))[1]
                # Using a random UUID instead of supporter ID here so that we don't unnecessarily expose them.
                logo_filename = '%s%s' % (uuid.uuid4(), extension)
                update_data['logo_filename'] = logo_filename
                image_storage = form.logo.data  # type: werkzeug.datastructures.FileStorage
                if supporter.logo_filename:
                    # Deleting old logo
                    try:
                        os.remove(os.path.join(get_logo_storage_dir(current_app), supporter.logo_filename))
                    except OSError as e:
                        logging.warning(e)
                # Saving new one
                image_storage.save(os.path.join(get_logo_storage_dir(current_app), logo_filename))

            old_name = supporter.user.name
            supporter.user.name = new_name
            username_changed = old_name != new_name

            updated_at = datetime.now(timezone.utc)
            if username_changed:
                supporter.user.last_updated = updated_at
                db.session.add(OldUsername(username=old_name))

            try:
                supporter.update(**update_data)
            except IntegrityError:
                db.session.rollback()
                form.username.errors.append("Username is already in use.")
                return self.render(
                    'admin/supporters/edit.html',
                    supporter=supporter,
                    form=form,
                )

            if username_changed:
                supporter.user.emit_event(
                    EVENT_USER_UPDATED,
                    old={"name": old_name},
                    new={"name": new_name},
                    updated_at=updated_at.isoformat(),
                )

            # set_state notifies the supporter if the state has changed
            supporter.set_state(form.state.data)

            return redirect(url_for('.details', supporter_id=supporter.id))

        return self.render(
            'admin/supporters/edit.html',
            supporter=supporter,
            form=form,
        )

    @expose('/<int:supporter_id>/stats')
    def details_stats(self, supporter_id):
        stats = AccessLog.get_hourly_usage(supporter_id=supporter_id)
        return Response(json.dumps([{'data': [[
                time.mktime(i[0].utctimetuple()) * 1000,
                i[1]
            ] for i in stats]}]),
            content_type='application/json; charset=utf-8')

    @expose('/approve')
    def approve(self):
        supporter_id = request.args.get('supporter_id')
        if request.args.get('limited'):
            Supporter.get(id=supporter_id).set_state(STATE_LIMITED)
        elif request.args.get('pre_revenue'):
            Supporter.get(id=supporter_id).set_state(STATE_PRE_REVENUE)
        else:
            Supporter.get(id=supporter_id).set_state(STATE_ACTIVE)
        flash.info('Supporter #%s has been approved.' % supporter_id)

        # Redirecting to the next pending supporter
        next_supporter = Supporter.get(state=STATE_PENDING)
        if next_supporter:
            return redirect(url_for('.details', supporter_id=next_supporter.id))
        else:
            flash.info('No more pending supporters.')
            return redirect(url_for('.index'))

    @expose('/reject')
    def reject(self):
        supporter_id = request.args.get('supporter_id')
        Supporter.get(id=supporter_id).set_state(STATE_REJECTED)
        flash.warning('Supporter #%s has been rejected.' % supporter_id)

        # Redirecting to the next pending supporter
        next_supporter = Supporter.get(state=STATE_PENDING)
        if next_supporter:
            return redirect(url_for('.details', supporter_id=next_supporter.id))
        else:
            flash.info('No more pending supporters.')
            return redirect(url_for('.index'))

    @expose('/wait')
    def wait(self):
        supporter_id = request.args.get('supporter_id')
        Supporter.get(id=supporter_id).set_state(STATE_WAITING)
        flash.info('Supporter #%s has been put into the waiting list.' % supporter_id)

        # Redirecting to the next pending supporter
        next_supporter = Supporter.get(state=STATE_PENDING)
        if next_supporter:
            return redirect(url_for('.details', supporter_id=next_supporter.id))
        else:
            flash.info('No more pending supporters.')
            return redirect(url_for('.index'))

    @expose('/revoke-token')
    def revoke_token(self):
        token_value = request.args.get('token_value')
        token = Token.get(value=token_value)
        token.revoke()
        flash.info('Token %s has been revoked.' % token_value)
        return redirect(url_for('.details', supporter_id=token.owner_id))

    @expose('/<int:supporter_id>/delete', methods=('GET', 'POST'))
    def delete(self, supporter_id):
        """Delete a supporter and their associated user account."""
        supporter = Supporter.get(id=supporter_id)
        if supporter is None:
            flash.error('Supporter not found.')
            return redirect(url_for('.index'))

        user = supporter.user
        form = DeleteSupporterForm()

        if request.method == 'GET':
            return self.render(
                'admin/supporters/delete.html',
                supporter=supporter,
                form=form,
            )

        if not form.validate_on_submit():
            for field, errors in form.errors.items():
                for error in errors:
                    flash.error(error)
            return self.render(
                'admin/supporters/delete.html',
                supporter=supporter,
                form=form,
            )

        if user.deleted:
            flash.warning('User is already deleted.')
            return redirect(url_for('.details', supporter_id=supporter_id))

        reason = form.reason.data.strip()

        try:
            # Delete supporter first (removes FK constraint)
            db.session.delete(supporter)
            db.session.flush()

            user.delete(current_user, reason)
            db.session.commit()

            user.emit_event(EVENT_USER_DELETED, reason=reason, moderator_id=current_user.id)
            flash.success('Supporter has been deleted.')
            return redirect(url_for('.index'))
        except Exception:
            db.session.rollback()
            flash.error('An error occurred while deleting the supporter.')
            logging.exception(f'Error deleting supporter {supporter_id}:')
            return redirect(url_for('.details', supporter_id=supporter_id))


class CommercialSupportersView(AdminBaseView):

    @expose('/')
    def index(self):
        page = get_int_query_param('page', default=1)
        if page < 1:
            return redirect(url_for('.index'))
        limit = 20
        offset = (page - 1) * limit

        state = _get_state_param()
        search = request.args.get('search') or None

        featured = _get_boolean_param('featured')

        standing_arg = request.args.get('standing')
        good_standing = None
        if standing_arg == 'good':
            good_standing = True
        elif standing_arg == 'bad':
            good_standing = False

        supporters, count = Supporter.get_all_commercial(
            limit=limit,
            offset=offset,
            state=state,
            featured=featured,
            good_standing=good_standing,
            search=search
        )
        return self.render('admin/commercial-supporters/index.html', supporters=supporters,
                           page=page, limit=limit, count=count, state_names=STATE_NAMES)


class PaymentsView(AdminBaseView):

    @expose('/')
    def list(self):
        page = get_int_query_param('page', default=1)
        is_donation_arg = request.args.get('is_donation')
        if is_donation_arg == "True":
            is_donation = True
        elif is_donation_arg == "False":
            is_donation = False
        else:
            is_donation = None
        if page < 1:
            return redirect(url_for('.list'))
        limit = 40
        offset = (page - 1) * limit
        payments, count = db_payment.list_payments(is_donation=is_donation, limit=limit, offset=offset)
        return self.render('admin/payments/list.html', payments=payments, is_donation=is_donation,
                           page=page, limit=limit, count=count)


class TokensView(AdminBaseView):

    @expose('/')
    def index(self):
        value = request.args.get('value')
        results = Token.search_by_value(value) if value else []
        return self.render('admin/tokens/search.html',
                           value=value, results=results)


class StatsView(AdminBaseView):

    IP_ADDR_TIMEOUT = 10

    @expose('/')
    def overview(self):
        return self.render(
            'admin/stats/overview.html',
            active_supporter_count=AccessLog.active_supporter_count(),
            top_downloaders=AccessLog.top_downloaders(10),
            token_actions=TokenLog.list(10)[0],
        )


    @staticmethod
    def dns_lookup(ip):
        try:
            data = socket.gethostbyaddr(ip)
            return data[0]
        except Exception as err:
            return None


    @staticmethod
    def lookup_ips(supporters):
        """ Try to lookup and cache as many reverse DNS as possible in a window of time """

        data = []
        timeout = time.monotonic() + StatsView.IP_ADDR_TIMEOUT
        for supporter in supporters:
            row = list(supporter)

            reverse = cache.get(supporter[0])
            if not reverse: 
                if time.monotonic() < timeout:
                    reverse = StatsView.dns_lookup(supporter[0])
                else:
                    reverse = None

            if reverse:
                cache.set(supporter[0], reverse, 3600)
                row[0] = reverse

            data.append(row)

        return data


    @expose('/top-ips/')
    def top_ips(self):
        days = get_int_query_param('days', default=7)

        non_commercial, commercial = AccessLog.top_ips(limit=100, days=days)

        non_commercial = StatsView.lookup_ips(non_commercial)
        commercial = StatsView.lookup_ips(commercial)
            
        return self.render(
            'admin/stats/top-ips.html',
            non_commercial=non_commercial,
            commercial=commercial,
            days=days
        )


    @expose('/top-tokens/')
    def top_tokens(self):
        days = get_int_query_param('days', default=7)

        non_commercial, commercial = AccessLog.top_tokens(limit=100, days=days)
        return self.render(
            'admin/stats/top-tokens.html',
            non_commercial=non_commercial,
            commercial=commercial,
            days=days
        )


    @expose('/token-log')
    def token_log(self):
        page = get_int_query_param('page', default=1)
        if page < 1:
            return redirect(url_for('.token_log'))
        limit = 20
        offset = (page - 1) * limit
        token_actions, count = TokenLog.list(limit=limit, offset=offset)
        return self.render(
            'admin/stats/token-log.html',
            token_actions=token_actions,
            page=page,
            limit=limit,
            count=count,
        )


    @expose('/usage')
    def hourly_usage_data(self):
        stats = AccessLog.get_hourly_usage()
        return Response(json.dumps([{'data': [[
                time.mktime(i[0].utctimetuple()) * 1000,
                i[1]
            ] for i in stats]}]),
            content_type='application/json; charset=utf-8')


    @expose('/supporters/')
    def supporters(self):

        total = Decimal()
        supporters = Supporter.get_active_supporters()
        for supporter in supporters:
            total += supporter.amount_pledged
            
        return self.render(
            'admin/stats/supporters.html',
            supporters=supporters,
            total=total
        )


class UserModelView(AdminModelView):
    column_list = ('name', 'email', 'member_since', 'is_blocked')
    column_labels = {
        'id': 'User ID',
        'name': 'Username',
        'email': 'Email',
        'member_since': 'Member Since',
        'is_blocked': 'Status'
    }
    column_searchable_list = ('name', 'email', 'unconfirmed_email')
    column_filters = ('name', 'email', 'member_since', 'is_blocked', 'id')
    column_default_sort = ('name', True)
    can_create = False
    can_delete = False
    can_view_details = True
    can_edit = False
    column_display_actions = True

    list_template = "admin/users/index.html"
    details_template = "admin/users/details.html"

    def __init__(self, session, **kwargs):
        super().__init__(User, session, **kwargs)

    def _apply_search(self, query, count_query, joins, count_joins, search):
        fields = (User.name, User.email, User.unconfirmed_email)
        for term in search.split():
            partial_match = or_(*(
                field.icontains(term, autoescape=True)
                for field in fields
            ))
            query = query.filter(partial_match)
            if count_query is not None:
                count_query = count_query.filter(partial_match)

        search = search.strip()
        if search:
            exact_match = or_(*(
                func.lower(field) == search.lower()
                for field in fields
            ))
            query = query.order_by(case((exact_match, 0), else_=1))

        return query, count_query, joins, count_joins

    @expose('/details/')
    def details_view(self):
        """Override details view to inject forms."""
        return_url = self.get_url('.index_view')

        user_id = request.args.get('id')
        if not user_id:
            flash.error('No user ID provided.')
            return redirect(return_url)

        model = self.get_one(user_id)
        if model is None:
            flash.error('User not found.')
            return redirect(return_url)

        verify_email_form = VerifyEmailForm()
        edit_username_form = EditUsernameForm()
        moderate_user_form = ModerateUserForm()
        delete_user_form = DeleteUserForm()
        change_email_form = ChangeEmailForm()

        return self.render(
            self.details_template,
            model=model,
            details_columns=self._details_columns,
            get_value=self.get_list_value,
            return_url=return_url,
            verify_email_form=verify_email_form,
            unverify_email_form=UnverifyEmailForm(),
            edit_username_form=edit_username_form,
            moderate_user_form=moderate_user_form,
            delete_user_form=delete_user_form,
            change_email_form=change_email_form,
        )

    @expose('/user/<int:user_id>/change-email', methods=['POST'])
    def change_email(self, user_id):
        """ Change a user's email address.

        Defers to the same helper as the supporter page so both behave identically.
        """
        user = User.query.get_or_404(user_id)

        form = ChangeEmailForm()
        if not form.validate_on_submit():
            for errors in form.errors.values():
                for error in errors:
                    flash.error(error)
            return redirect(url_for('.details_view', id=user_id))

        # the helper reports its own failures: it commits partway through, so a
        # rollback out here could not undo the change anyway
        _apply_admin_email_change(user, form)
        return redirect(url_for('.details_view', id=user_id))

    @expose('/user/<int:user_id>/email-in-use', methods=['POST'])
    def email_in_use(self, user_id):
        """ Report which other accounts already hold an address.

        Backs the warning in the change email dialog. Sharing an address is
        allowed, so this only ever reports, it never rejects. Read only, and
        the address travels in the body rather than the query string to keep it
        out of access logs.
        """
        payload = request.get_json(silent=True) or {}
        others = User.get_others_using_email(payload.get("email"), exclude_user_id=user_id)
        email = (payload.get("email") or "").strip().lower()
        return jsonify({"accounts": [
            {
                "name": other.name,
                "confirmed": (other.email or "").lower() == email,
            }
            for other in others
        ]})

    @expose('/user/<int:user_id>/verify-email', methods=['POST'])
    def verify_user_email(self, user_id):
        """Verify a user's email address manually"""
        form = VerifyEmailForm()
        user = User.query.get_or_404(user_id)

        if not form.validate_on_submit():
            flash.error('Invalid form submission.')
            return redirect(url_for('.details_view', id=user_id))

        try:
            old_email = user.email
            new_email = user.unconfirmed_email
            user.verify_email_manually(current_user, f"Email manually verified by moderator {current_user.name}.")
            db.session.commit()

            user.emit_event(
                EVENT_USER_UPDATED,
                old={"email": old_email},
                new={"email": new_email},
                updated_at=user.email_confirmed_at.isoformat(),
            )

            flash.success(f'Email for {user.name} has been manually verified.')
        except ValueError as e:
            flash.error(str(e))
        except Exception as e:
            db.session.rollback()
            flash.error('An error occurred while verifying the email.')
            logging.exception(f'Error verifying email for user {user_id}:')

        return redirect(url_for('.details_view', id=user_id))

    @expose('/user/<int:user_id>/unverify-email', methods=['POST'])
    def unverify_user_email(self, user_id):
        """Unverify a user's email address manually"""
        # Accept URL-encoded values for programmatic use, preferring body values if both are present
        form = UnverifyEmailForm(
            formdata=werkzeug.datastructures.CombinedMultiDict([request.form, request.args])
        )
        user = User.query.get_or_404(user_id)

        if not form.validate_on_submit():
            flash.error('Invalid form submission.')
            return redirect(url_for('.details_view', id=user_id))

        try:
            old_email = user.email
            user.unverify_email_manually(
                current_user,
                f"Email manually unverified by moderator {current_user.name}.",
                mark_bounced=form.mark_bounced.data,
            )
            db.session.commit()

            user.emit_event(
                EVENT_USER_UPDATED,
                old={"email": old_email},
                new={"email": None},
                updated_at=user.last_updated.isoformat(),
            )

            flash.success(f'Email for {user.name} has been manually unverified.')
        except ValueError as e:
            flash.error(str(e))
        except Exception as e:
            db.session.rollback()
            flash.error('An error occurred while unverifying the email.')
            logging.exception(f'Error unverifying email for user {user_id}:')

        return redirect(url_for('.details_view', id=user_id))

    @expose('/user/<int:user_id>/edit-username', methods=['POST'])
    def edit_username(self, user_id):
        """Edit a user's username"""
        form = EditUsernameForm()
        user = User.query.get_or_404(user_id)

        if not form.validate_on_submit():
            for field, errors in form.errors.items():
                for error in errors:
                    flash.error(error)
            return redirect(url_for('.details_view', id=user_id))

        new_username = form.username.data.strip()
        reason = (form.reason.data or "").strip()

        username_error = _username_change_error(user, new_username)
        if username_error is not None:
            flash.error(username_error)
            return redirect(url_for('.details_view', id=user_id))

        try:
            old_username = user.name
            user.name = new_username
            user.last_updated = datetime.now(timezone.utc)

            log_message = f"Username changed from '{old_username}' to '{new_username}'."
            if reason:
                log_message += f" {reason}"
            user.moderate(current_user, "edit_username", log_message)

            db.session.add(OldUsername(username=old_username))

            db.session.commit()
            user.emit_event(
                EVENT_USER_UPDATED,
                old={"name": old_username},
                new={"name": new_username},
                updated_at=user.last_updated.isoformat(),
            )
            flash.success("Username updated successfully.")
        except Exception as e:
            db.session.rollback()
            flash.error(f"Error updating username: {str(e)}")

        return redirect(url_for('.details_view', id=user_id))

    @expose('/user/<int:user_id>/moderate', methods=['POST'])
    def moderate_user(self, user_id):
        """Handle user moderation actions"""
        form = ModerateUserForm()
        user = User.query.get_or_404(user_id)

        if not form.validate_on_submit():
            for field, errors in form.errors.items():
                for error in errors:
                    flash.error(error)
            return redirect(url_for('.details_view', id=user_id))

        action = form.action.data
        reason = form.reason.data.strip()

        if action not in ['block', 'unblock', 'comment']:
            flash.error('Invalid moderation action.')
            return redirect(url_for('.details_view', id=user_id))

        try:
            if action == "block":
                if user.is_blocked:
                    flash.warning('User is already blocked.')
                else:
                    user.block(current_user, reason)
                    flash.success(f'User {user.name} has been blocked.')
            elif action == "unblock":
                if not user.is_blocked:
                    flash.warning('User is not currently blocked.')
                else:
                    user.unblock(current_user, reason)
                    flash.success(f'User {user.name} has been unblocked.')
            elif action == "comment":
                user.moderate(current_user, "comment", reason)
                flash.success(f'Moderation note added for user {user.name}.')

            db.session.commit()

        except ValueError as e:
            flash.error(str(e))
        except Exception as e:
            db.session.rollback()
            flash.error(f'An error occurred while processing the {action} action.')
            logging.exception(f'Error in moderation action {action} for user {user_id}:')

        return redirect(url_for('.details_view', id=user_id))

    @expose('/user/<int:user_id>/delete', methods=['POST'])
    def delete_user(self, user_id):
        """Handle user deletion with confirmation.

        If the user is a supporter, deletion is refused and the admin
        is directed to delete through the supporter portal instead.
        """
        form = DeleteUserForm()
        user = User.query.get_or_404(user_id)

        if not form.validate_on_submit():
            for field, errors in form.errors.items():
                for error in errors:
                    flash.error(error)
            return redirect(url_for('.details_view', id=user_id))

        if user.deleted:
            flash.warning('User is already deleted.')
            return redirect(url_for('.details_view', id=user_id))

        if user.supporter:
            flash.error(
                Markup(
                    'This user is a supporter. Please delete them through the '
                    '<a href="{}">Supporter Portal</a> instead.'.format(
                        url_for('supportersview.details', supporter_id=user.supporter.id)
                    )
                )
            )
            return redirect(url_for('.details_view', id=user_id))

        reason = form.reason.data.strip()

        try:
            user.delete(current_user, reason)
            db.session.commit()
            user.emit_event(EVENT_USER_DELETED, reason=reason, moderator_id=current_user.id)
            flash.success('User has been deleted.')
        except Exception:
            db.session.rollback()
            flash.error('An error occurred while deleting the user.')
            logging.exception(f'Error deleting user {user_id}:')

        return redirect(url_for('.details_view', id=user_id))


class OldUsernameModelView(AdminModelView):
    column_list = ('username', 'deleted_at')
    column_searchable_list = ('username',)
    can_edit = False
    can_view_details = False

    def __init__(self, session, **kwargs):
        super().__init__(OldUsername, session, **kwargs)


class PrivilegeBitmapField(SelectMultipleField):
    """ A checkbox group that maps the OAuth2 client privileges bitmap column
    to/from a list of selected privilege flags. """

    widget = ListWidget(prefix_label=False)
    option_widget = CheckboxInput()

    def __init__(self, *args, **kwargs):
        # the choices are fixed to the known privilege flags, ignore anything
        # flask-admin tries to infer for the underlying Integer column
        kwargs.pop("choices", None)
        kwargs["coerce"] = int
        super().__init__(*args, **kwargs)
        self.choices = [
            (privilege.value, OAUTH2_CLIENT_PRIVILEGE_LABELS[privilege])
            for privilege in OAuth2ClientPrivilege
        ]

    def process_data(self, value):
        # value is the integer bitmap coming from the model instance
        granted = OAuth2ClientPrivilege(value or 0)
        self.data = [privilege.value for privilege in OAuth2ClientPrivilege if privilege in granted]

    def populate_obj(self, obj, name):
        bitmap = 0
        for value in self.data or []:
            bitmap |= value
        setattr(obj, name, bitmap)


class RestrictedScopeField(SelectMultipleField):
    """ A checkbox group listing the restricted scopes, mapped to/from the
    ``restricted_scopes`` relation of a client. """

    widget = ListWidget(prefix_label=False)
    option_widget = CheckboxInput()

    def __init__(self, *args, **kwargs):
        # the choices are the restricted scopes in the database, ignore anything
        # flask-admin tries to infer for the underlying relationship
        kwargs.pop("choices", None)
        # flask-admin adds this for the QuerySelectMultipleField it would have built
        # for a relationship, a plain SelectMultipleField does not accept it
        kwargs.pop("allow_blank", None)
        kwargs["coerce"] = int
        super().__init__(*args, **kwargs)
        self.choices = [
            (scope.id, scope.name)
            for scope in db.session
            .query(OAuth2Scope)
            .filter(OAuth2Scope.restricted.is_(True))
            .order_by(OAuth2Scope.name)
        ]

    def process_data(self, value):
        # value is the list of scopes currently granted to the client. A scope that
        # is no longer restricted keeps its (now meaningless) grant row, so add it to
        # the choices as well, otherwise the form could neither show nor save it.
        scopes = list(value or [])
        known = {choice[0] for choice in self.choices}
        for scope in scopes:
            if scope.id not in known:
                self.choices.append((scope.id, f"{scope.name} (no longer restricted)"))
        self.data = [scope.id for scope in scopes]

    def populate_obj(self, obj, name):
        selected = set(self.data or [])
        if selected:
            scopes = db.session.query(OAuth2Scope).filter(OAuth2Scope.id.in_(selected)).all()
        else:
            scopes = []
        setattr(obj, name, scopes)


class RedirectUriListField(TextAreaField):
    """ Edits the ``redirect_uris`` ARRAY(Text) column as one URI per line.

    Each URI is checked with the same validators ApplicationForm applies when an
    owner edits their own application, so the admin cannot save a client that the
    user facing form would have rejected. """

    # instantiated once: these validators are stateless
    _uri_validators = (
        validators.URL(require_tld=False, message="is not a valid URL"),
        CustomURLValidator(message="must use http or https"),
    )

    def _value(self):
        if isinstance(self.data, (list, tuple)):
            return "\n".join(self.data)
        return self.data or ""

    def process_formdata(self, valuelist):
        raw = valuelist[0] if valuelist else ""
        self.data = [line.strip() for line in raw.splitlines() if line.strip()]

    def pre_validate(self, form):
        # StopValidation rather than ValidationError: it skips the rest of the chain,
        # including the InputRequired flask-admin appends for this NOT NULL column,
        # which clears field.errors before raising its own generic message.
        if not self.data:
            raise validators.StopValidation("At least one authorization callback URL is required.")

        problems = []
        for uri in self.data:
            # the validators only read .data and .name off the field
            proxy = SimpleNamespace(data=uri, name=self.name)
            for validator in self._uri_validators:
                try:
                    validator(form, proxy)
                except validators.ValidationError as error:
                    # report every bad line at once, not just the first
                    problems.append(f"'{uri}' {error.args[0]}.")
                    break

        if problems:
            self.errors.extend(problems)
            raise validators.StopValidation()


class OAuth2ClientModelView(AdminModelView):
    """Admin view for managing OAuth2 applications and their privileges."""
    edit_template = "admin/oauth_client/edit.html"

    column_list = ("client_id", "name", "owner_id", "privileges", "restricted_scopes", "client_id_issued_at")
    column_labels = {
        "client_id": "Client ID",
        "name": "Name",
        "owner_id": "Owner ID",
        "privileges": "Privileges",
        "restricted_scopes": "Restricted Scopes",
        "client_id_issued_at": "Issued At",
    }
    column_searchable_list = ("client_id", "name")
    column_default_sort = ("client_id_issued_at", True)

    can_create = False
    can_delete = False
    can_edit = True
    can_view_details = True

    # client_id, client_secret and client_id_issued_at identify the client and are
    # deliberately left out; owner_id is omitted because there is no FK to validate
    # a new owner against (user data lives in the MB database).
    form_columns = ("name", "description", "website", "redirect_uris", "privileges", "restricted_scopes")
    form_overrides = {
        # name and website are Text columns, which flask-admin would otherwise
        # render as textareas; they are single line values like in ApplicationForm
        "name": StringField,
        "website": StringField,
        "privileges": PrivilegeBitmapField,
        "restricted_scopes": RestrictedScopeField,
        "redirect_uris": RedirectUriListField,
    }
    # Length and URL rules mirror ApplicationForm in metabrainz/oauth/forms.py.
    # flask-admin appends InputRequired itself for the NOT NULL columns.
    form_args = {
        "name": {
            "label": "Name",
            "validators": [validators.Length(min=3, max=64)],
        },
        "description": {
            "label": "Description",
            "validators": [validators.Length(min=3, max=512)],
        },
        # nullable in the schema and some existing rows have no website, so it
        # stays optional here rather than blocking edits to those clients
        "website": {
            "label": "Homepage",
            # flask-admin returns a form_overrides field before it runs the column
            # converter, so the converter's own "empty string -> NULL" filter for
            # nullable columns never gets attached. Clearing the field would
            # otherwise store '' instead of NULL.
            # strip before the emptiness test: Optional() strips the raw data
            # before deciding to skip the URL validators, so a whitespace only
            # homepage would otherwise be stored verbatim
            "filters": [lambda value: (value or "").strip() or None],
            "validators": [
                validators.Optional(),
                validators.URL(require_tld=False, message="Homepage is not a valid URL."),
                CustomURLValidator(message="Homepage must use http or https."),
            ],
        },
        "redirect_uris": {
            "label": "Authorization callback URLs",
            "description": "One URL per line.",
        },
        # the column is NOT NULL, but an empty selection (no privileges) is valid, so
        # drop the InputRequired validator flask-admin would otherwise add.
        "privileges": {"label": "Privileges", "validators": []},
        "restricted_scopes": {
            "label": "Restricted scopes",
            "description": "Restricted scopes this application is allowed to request.",
            "validators": [],
        },
    }

    @staticmethod
    def _format_privileges(view, context, model, name):
        labels = model.privilege_labels()
        return ", ".join(labels) if labels else "—"

    @staticmethod
    def _format_restricted_scopes(view, context, model, name):
        names = sorted(scope.name for scope in model.restricted_scopes)
        return ", ".join(names) if names else "—"

    column_formatters = {
        "privileges": _format_privileges,
        "restricted_scopes": _format_restricted_scopes,
    }
    column_formatters_detail = {
        "privileges": _format_privileges,
        "restricted_scopes": _format_restricted_scopes,
    }

    def __init__(self, session, **kwargs):
        super().__init__(OAuth2Client, session, **kwargs)


class DomainBlacklistModelView(AdminModelView):
    """Admin view for managing blacklisted email domains."""
    column_list = ('domain', 'reason', 'created_at')
    column_labels = {
        'domain': 'Domain',
        'reason': 'Reason',
        'created_at': 'Created At'
    }
    column_searchable_list = ('domain', 'reason')
    column_filters = ('domain', 'created_at')
    column_default_sort = ('created_at', True)
    can_create = True
    can_delete = True
    can_edit = True
    can_view_details = True

    form_columns = ('domain', 'reason')

    def __init__(self, session, **kwargs):
        super().__init__(DomainBlacklist, session, **kwargs)

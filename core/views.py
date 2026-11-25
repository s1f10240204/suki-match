import json
from datetime import timedelta

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.staticfiles import finders
from django.contrib.auth.decorators import login_required
from django.db.models import Avg, Count, Exists, F, OuterRef, Q, Sum
from django.conf import settings
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.contrib.auth.password_validation import get_default_password_validators
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django.templatetags.static import static

from . import images, line_api, line_chat, services, skills
from .forms import (AccountForm, ActivityBaseForm, ApplicationForm, CancelForm, HelpRequestForm, MessageForm,
                    NotificationSettingForm, ProfileForm, ReportForm, ReviewForm)
from . import geocoding
from .geocoding import area_label_for
from .models import (Application, ChatHide, DuplicatePhotoFlag, HelpRequest, Inquiry, InquiryReply, Match, Message,
                     PointTransaction, PresetTag, ProfileView, SupportQuestion,
                     PushSubscription,
                     Review, Sanction, Skill, User, UserBlock)
from .services import ServiceError


def _run(request, action, success=''):
    """サービス呼び出しの ServiceError をメッセージ表示に変換する。"""
    try:
        result = action()
    except ServiceError as e:
        messages.error(request, str(e))
        return None
    if success:
        messages.success(request, success)
    return result


def _celebration(user, help_request, matches, key, role):
    """完了セレブレーション表示用のデータ(相手・分数・ポイント)。"""
    reviewed_ids = set(Review.objects.filter(
        reviewer=user, help_request=help_request).values_list('reviewee_id', flat=True))
    rows = []
    for m in matches:
        earned = (PointTransaction.objects.filter(
            help_request=help_request, user=m.helper,
            kind=PointTransaction.Kind.EARNED).aggregate(t=Sum('amount'))['t'] or 0)
        partner = m.helper if role == 'requester' else help_request.requester
        rows.append({
            'name': m.helper.username if role == 'requester' else help_request.requester.username,
            'minutes': services.effective_minutes(m, help_request, timezone.now()),
            'points': earned,
            'review_anchor': (f'review-form-{partner.pk}'
                              if partner.pk not in reviewed_ids else ''),
        })
    return {'key': key, 'role': role, 'rows': rows,
            'request_pk': help_request.pk, 'title': help_request.title,
            'total_points': sum(r['points'] for r in rows)}


def _viewpoints(user):
    """距離の基準点: 現在地と活動拠点。"""
    points = [(user.latitude, user.longitude)] if user.has_location else []
    return points + [(b.latitude, b.longitude) for b in user.bases.all()]


# ---------- 依頼 ----------

def privacy_policy(request):
    return render(request, 'core/privacy.html')


def terms_of_service(request):
    return render(request, 'core/terms.html')


def help_request_list(request):
    services.expire_requests()
    tab = 'scheduled' if request.GET.get('tab') == 'scheduled' else 'now'
    near = request.GET.get('near') == '1'
    if near:
        show_all = False
    elif 'all' in request.GET:
        show_all = request.GET.get('all') == '1'
    else:
        # 既定: シンプルUIではすべて表示(500m以内はボタンで明示的に選ぶ)。通常UIは半径内。
        show_all = bool(request.user.is_authenticated and getattr(request.user, 'simple_ui', False))
    qs = (HelpRequest.objects.filter(status__in=[HelpRequest.Status.OPEN, HelpRequest.Status.IN_PROGRESS],
                                     expires_at__gt=timezone.now(),
                                     scheduled_for__isnull=(tab == 'now'))
          .exclude(requester__is_shadow_banned=True)
          .annotate(joined_active=Count('matches', filter=Q(matches__status__in=[Match.Status.IN_PROGRESS, Match.Status.DONE])))
          .filter(headcount__gt=F('joined_active'))
          .select_related('requester').prefetch_related('required_skills', 'preset_tags'))
    if request.user.is_authenticated:
        blocked_ids = services.blocked_user_ids(request.user)
        if blocked_ids:
            qs = qs.exclude(requester_id__in=blocked_ids)
    q = request.GET.get('q', '').strip()
    tag_id = request.GET.get('tag', '')
    skill_id = request.GET.get('skill', '')
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(description__icontains=q) | Q(area_label__icontains=q))
    if tag_id.isdigit():
        qs = qs.filter(preset_tags__id=int(tag_id))
    if skill_id.isdigit():
        qs = qs.filter(required_skills__id=int(skill_id))
    if tag_id.isdigit() or skill_id.isdigit():
        qs = qs.distinct()
    help_requests = list(qs.order_by('scheduled_for' if tab == 'scheduled' else 'expires_at'))
    for hr in help_requests:
        hr.remaining = hr.headcount - hr.joined_active
    ratings = services.rating_map({hr.requester_id for hr in help_requests})
    for hr in help_requests:
        hr.rating_avg, hr.rating_count = ratings.get(hr.requester_id, (None, 0))

    user = request.user
    points = _viewpoints(user) if user.is_authenticated else []
    if points:
        for hr in help_requests:
            exact = min(services.distance_m(lat, lng, hr.latitude, hr.longitude) for lat, lng in points)
            public = min(services.distance_m(lat, lng, hr.public_latitude, hr.public_longitude) for lat, lng in points)
            hr.within_radius = exact <= services.RADIUS_METERS
            hr.distance_text = services.distance_label(public)
            hr.skill_ok = hr.requester_id != user.pk and services.skill_matches(user, hr)
            # 登録スキルと一致する(スキル指定のある)依頼は「おすすめ」として上に出す
            hr.recommended = hr.skill_ok and bool(hr.required_skills.all())
            hr.sort_key = (not hr.recommended, public)
        if not show_all:
            help_requests = [hr for hr in help_requests if hr.within_radius]
        help_requests.sort(key=lambda hr: hr.sort_key)
    recommended = [hr for hr in help_requests if getattr(hr, 'recommended', False)]
    others = [hr for hr in help_requests if not getattr(hr, 'recommended', False)]
    celebration = None
    if user.is_authenticated:
        done_match = (Match.objects.filter(
            helper=user, status=Match.Status.DONE,
            completed_at__gte=timezone.now() - timedelta(days=14))
            .select_related('help_request').order_by('-completed_at').first())
        if done_match is not None:
            celebration = _celebration(user, done_match.help_request, [done_match],
                                       f'match-{done_match.pk}', 'helper')
    return render(request, 'core/help_request_list.html', {
        'celebration': celebration, 'celebrate_away': bool(celebration),
        'help_requests': help_requests, 'recommended': recommended, 'others': others,
        'located': bool(points), 'show_all': show_all, 'near': near, 'tab': tab, 'radius': services.RADIUS_METERS,
        'photo_block_reason': services.photo_block_reason(user) if user.is_authenticated else '',
        'q': q, 'preset_tags': PresetTag.objects.all(), 'all_skills': Skill.objects.all(),
        'selected_tag': int(tag_id) if tag_id.isdigit() else '',
        'selected_skill': int(skill_id) if skill_id.isdigit() else '',
        'filtering': bool(q or tag_id or skill_id)})


@login_required
def help_request_create(request):
    reason = services.post_block_reason(request.user)
    if reason:
        messages.error(request, reason)
        return redirect('core:profile')
    initial = {'latitude': request.user.latitude, 'longitude': request.user.longitude}
    if request.method == 'GET':
        src_pk = request.GET.get('from', '')
        source = request.user.requests.filter(pk=int(src_pk)).first() if src_pk.isdigit() else None
        if source is not None:
            initial.update({
                'title': source.title, 'description': source.description,
                'duration_minutes': source.duration_minutes,
                'latitude': source.latitude, 'longitude': source.longitude,
                'address_detail': source.address_detail, 'mode': source.mode,
                'chat_retention_days': source.chat_retention_days,
                'work_mode_pref': source.work_mode_pref,
                'preset_tags': list(source.preset_tags.all()),
                'headcount_choice': source.headcount if source.headcount <= 4 else 'custom',
                'headcount_custom': source.headcount if source.headcount > 4 else None,
                'skill_names': ', '.join(s.name for s in source.required_skills.all()),
            })
            messages.info(request, '前回の依頼内容をコピーしました。場所と内容を確認して投稿してください。')
    form = HelpRequestForm(request.POST or None, request.FILES or None, initial=initial, user=request.user)
    if request.method == 'POST' and form.is_valid():
        help_request = form.save()
        try:
            count = services.publish_request(help_request)
        except ServiceError as exc:
            help_request.delete()
            messages.error(request, str(exc))
            return redirect('core:help_request_create')
        messages.success(request, f'依頼を投稿しました({help_request.points_cost}pt使用)。近くの{count}人に通知しました。')
        return redirect('core:help_request_detail', pk=help_request.pk)
    return render(request, 'core/help_request_form.html', {'form': form, 'points_balance': request.user.points})


def help_request_detail(request, pk):
    services.expire_requests()
    help_request = get_object_or_404(
        HelpRequest.objects.select_related('requester').prefetch_related('required_skills', 'preset_tags'), pk=pk)
    user = request.user
    if help_request.requester.is_shadow_banned and not (
            user.is_authenticated and (user.is_staff or user.pk == help_request.requester_id
                                       or help_request.matches.filter(helper=user).exists())):
        raise Http404  # ゴーストBan中の依頼は、関係者以外には存在しないものとして扱う
    match = help_request.active_match or help_request.matches.filter(
        status=Match.Status.DONE).select_related('helper').first()
    is_requester = user.is_authenticated and user.pk == help_request.requester_id
    is_helper = user.is_authenticated and help_request.matches.filter(
        helper=user, status=Match.Status.IN_PROGRESS).exists()

    help_request.requester.rating_avg, help_request.requester.rating_count = services.rating_summary(
        help_request.requester)
    participants = list(help_request.active_matches)
    for participant in participants:
        participant.work_finished = services.match_work_finished(participant)
    my_match = None
    if is_requester or is_helper:
        now = timezone.now()
        for participant in participants:
            participant.work_basis = services.effective_minutes(participant, help_request, now)
            participant.work_measured = services.measured_minutes(participant, help_request, now)
            if is_helper and participant.helper_id == user.pk:
                my_match = participant
    for participant in participants:
        participant.helper.rating_avg, participant.helper.rating_count = services.rating_summary(participant.helper)
    if match is not None:
        match.helper.rating_avg, match.helper.rating_count = services.rating_summary(match.helper)
    context = {
        'help_request': help_request, 'match': match, 'my_match': my_match,
        'is_requester': is_requester, 'is_helper': is_helper,
        'show_exact': services.can_view_exact_location(user, help_request),
        'cancel_form': CancelForm(),
        'participants': participants,
        'slots_left': help_request.slots_left,
        'accepting': help_request.accepting,
    }
    if user.is_authenticated and not is_requester:
        points = _viewpoints(user)
        if points:
            context['distance_text'] = services.distance_label(min(
                services.distance_m(lat, lng, help_request.public_latitude, help_request.public_longitude)
                for lat, lng in points))
        if help_request.accepting:
            context['help_block_reason'] = services.accept_block_reason(user)
            context['skill_ok'] = services.skill_matches(user, help_request)
            context['my_application'] = help_request.applications.filter(applicant=user).first()
            context['application_form'] = ApplicationForm()
    if is_requester and help_request.mode == HelpRequest.Mode.APPROVAL and help_request.status in (
            HelpRequest.Status.OPEN, HelpRequest.Status.IN_PROGRESS):
        context['applications'] = (help_request.applications.filter(status=Application.Status.APPLIED)
                                   .exclude(applicant__is_shadow_banned=True)
                                   .select_related('applicant'))
        for app in context['applications']:
            app.applicant.rating_avg, app.applicant.rating_count = services.rating_summary(app.applicant)
    if is_requester and help_request.status == HelpRequest.Status.DONE:
        done_matches = list(
            help_request.matches.filter(status=Match.Status.DONE).select_related('helper'))
        tipped_ids = services.tipped_helper_ids(help_request, user)
        for dm in done_matches:
            dm.tipped = dm.helper_id in tipped_ids
        context['done_matches'] = done_matches
        context['tip_dialog'] = request.GET.get('tipped') == '1'
        context['celebration'] = _celebration(user, help_request, done_matches,
                                              f'req-{help_request.pk}', 'requester')
        context['celebrate_force'] = request.GET.get('completed') == '1'
        context['celebrate_has_untipped'] = any(not dm.tipped for dm in done_matches)
    elif user.is_authenticated and help_request.status == HelpRequest.Status.DONE:
        own_done = help_request.matches.filter(
            helper=user, status=Match.Status.DONE).select_related('helper').first()
        if own_done is not None:
            context['celebration'] = _celebration(user, help_request, [own_done],
                                                  f'match-{own_done.pk}', 'helper')
    context['can_repost'] = is_requester and help_request.status in (
        HelpRequest.Status.DONE, HelpRequest.Status.CANCELED, HelpRequest.Status.EXPIRED)
    if match is not None and (is_requester or is_helper):
        context['chat_open'] = services.chat_is_open(match)
        context['chat_history_visible'] = services.chat_history_visible(match)
        context['retention_deadline'] = services.chat_retention_deadline(match)
        if match.status == Match.Status.IN_PROGRESS:
            context['grace_seconds'] = services.grace_remaining_seconds(match)
        pass  # レビュー対象は return 直前のペア単位の計算で入れる
    if user.is_authenticated and (is_requester or help_request.matches.filter(helper=user).exists()):
        reviewed_ids = set(Review.objects.filter(
            reviewer=user, help_request=help_request).values_list('reviewee_id', flat=True))
        targets = []
        for dm in help_request.matches.filter(status=Match.Status.DONE).select_related('helper'):
            if user.pk not in dm.participants():
                continue
            partner = dm.other_user(user)
            if partner.pk not in reviewed_ids:
                targets.append({'user': partner, 'match': dm})
        context['review_targets'] = targets
        if targets:
            context['review_target'] = targets[0]['user']
            context['review_form'] = ReviewForm()
    if help_request.status == HelpRequest.Status.IN_PROGRESS:
        progress_done = list(help_request.matches.filter(
            status=Match.Status.DONE).select_related('helper'))
        for dm in progress_done:
            dm.awarded = (PointTransaction.objects.filter(
                help_request=help_request, user=dm.helper,
                kind=PointTransaction.Kind.EARNED).aggregate(t=Sum('amount'))['t'] or 0)
        context['done_matches_progress'] = progress_done
    return render(request, 'core/help_request_detail.html', context)


@login_required
@require_POST
def accept_help_request(request, pk):
    help_request = get_object_or_404(HelpRequest, pk=pk)
    _run(request, lambda: services.accept_first_come(help_request, request.user,
                                                     request.POST.get('work_mode', 'remote')),
         'お手伝いが決まりました。チャットで依頼者と連絡を取りましょう。')
    return redirect('core:help_request_detail', pk=pk)


@login_required
@require_POST
def apply_help_request(request, pk):
    help_request = get_object_or_404(HelpRequest, pk=pk)
    form = ApplicationForm(request.POST)
    if form.is_valid():
        _run(request, lambda: services.apply(help_request, request.user, form.cleaned_data['message'],
                                             (form.cleaned_data.get('work_mode') or 'qr')),
             '応募しました。依頼者の承認をお待ちください。')
    return redirect('core:help_request_detail', pk=pk)


@login_required
@require_POST
def withdraw_application(request, pk):
    application = get_object_or_404(Application, pk=pk, applicant=request.user)
    _run(request, lambda: services.withdraw(application, request.user), '応募を取り消しました。')
    return redirect('core:help_request_detail', pk=application.help_request_id)


@login_required
@require_POST
def approve_application(request, pk):
    application = get_object_or_404(Application.objects.select_related('help_request', 'applicant'), pk=pk)
    _run(request, lambda: services.approve(application, request.user),
         f'{application.applicant.username}さんにお願いしました。')
    return redirect('core:help_request_detail', pk=application.help_request_id)


def _work_back(request, match):
    nxt = request.POST.get('next') or ''
    if url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        return redirect(nxt)
    return redirect('core:help_request_detail', pk=match.help_request_id)


@login_required
@require_POST
def work_start(request, pk):
    match = get_object_or_404(Match.objects.select_related('help_request'), pk=pk)
    _run(request, lambda: services.start_work(match, request.user), '作業を開始しました。')
    return _work_back(request, match)


@login_required
@require_POST
def work_stop(request, pk):
    match = get_object_or_404(Match.objects.select_related('help_request'), pk=pk)
    _run(request, lambda: services.stop_work(match, request.user), '作業を終了しました。お疲れさまでした。')
    return _work_back(request, match)


@login_required
@require_POST
def work_declare(request, pk):
    match = get_object_or_404(Match.objects.select_related('help_request'), pk=pk)
    _run(request, lambda: services.declare_minutes(match, request.user, request.POST.get('minutes')),
         '作業時間を申告しました。')
    return _work_back(request, match)


@login_required
@require_POST
def work_declaration_review(request, pk):
    match = get_object_or_404(Match.objects.select_related('help_request'), pk=pk)
    approve = request.POST.get('decision') == 'approve'
    _run(request, lambda: services.review_declaration(match, request.user, approve),
         '申告を承認しました。' if approve else '申告を却下しました。')
    return _work_back(request, match)


@login_required
@require_POST
def tip_match(request, pk):
    match = get_object_or_404(Match.objects.select_related('help_request'), pk=pk)
    amount = _run(request, lambda: services.tip_helper(match, request.user, request.POST.get('amount', '')))
    url = reverse('core:help_request_detail', kwargs={'pk': match.help_request_id})
    if amount is not None:
        messages.success(request, f'{match.helper.username}さんに{amount}ptのチップを渡しました。')
        url += '?tipped=1'
    return redirect(url)


@login_required
@require_POST
def complete_help_request(request, pk):
    help_request = get_object_or_404(HelpRequest, pk=pk)
    _run(request, lambda: services.complete(help_request, request.user),
         '完了しました。お相手のレビューをお願いします。')
    help_request.refresh_from_db()
    url = reverse('core:help_request_detail', args=[pk])
    if help_request.status == HelpRequest.Status.DONE:
        url += '?completed=1'
    return redirect(url)


@login_required
@require_POST
def complete_match(request, pk):
    """依頼者が特定のヘルパーとの分だけを完了する(1人ごとの完了)。"""
    match = get_object_or_404(Match.objects.select_related('help_request'), pk=pk)
    _run(request, lambda: services.complete_match(match, request.user),
         f'{match.helper.username}さんの分を完了しました。')
    match.help_request.refresh_from_db()
    if match.help_request.status == HelpRequest.Status.DONE:
        return redirect(reverse('core:help_request_detail', args=[match.help_request_id]) + '?completed=1')
    return _work_back(request, match)


@login_required
@require_POST
def cancel_help_request(request, pk):
    help_request = get_object_or_404(HelpRequest, pk=pk)
    form = CancelForm(request.POST)
    reason = form.cleaned_data['reason'] if form.is_valid() else ''
    try:
        sanction = services.cancel(help_request, request.user, reason)
    except ServiceError as e:
        messages.error(request, str(e))
    else:
        messages.info(request, 'キャンセルしました。')
        if sanction is not None:
            messages.warning(request, f'ペナルティ: {sanction.get_level_display()}({sanction.reason})')
    return redirect('core:help_request_detail', pk=pk)


@login_required
@require_POST
def submit_review(request, pk):
    help_request = get_object_or_404(HelpRequest, pk=pk)
    form = ReviewForm(request.POST)
    if form.is_valid():
        reviewee_raw = request.POST.get('reviewee', '')
        reviewee = int(reviewee_raw) if reviewee_raw.isdigit() else None
        _run(request, lambda: services.submit_review(help_request, request.user, form.cleaned_data['rating'],
                                                     form.cleaned_data['comment'], reviewee),
             'レビューを送信しました。')
    else:
        messages.error(request, '評価を選んでください。')
    return redirect('core:help_request_detail', pk=pk)


# ---------- チャット ----------

@login_required
def chat(request, pk):
    match = get_object_or_404(Match.objects.select_related('help_request__requester', 'helper'), pk=pk)
    if request.user.pk not in services.chat_participants(match.help_request):
        raise Http404
    request.suppress_active_request_pk = match.help_request_id  # 上部の進行中バーと重複させない
    form = MessageForm(request.POST or None, request.FILES or None)
    if request.method == 'POST' and form.is_valid():  # JavaScriptが使えない環境向け
        reply_raw = request.POST.get('reply_to') or ''
        _run(request, lambda: services.post_message(
            match, request.user, form.cleaned_data['body'], form.cleaned_data.get('image'),
            int(reply_raw) if reply_raw.isdigit() else None,
            stamp=form.cleaned_data.get('stamp') or ''))
        return redirect('core:chat', pk=pk)

    help_request = match.help_request
    marked = services.mark_chat_read(help_request, request.user)
    if marked:  # ページを開いて既読にした場合も、送信者へリアルタイムに知らせる
        services.push(services.chat_group_name(help_request),
                      {'type': 'chat.read', 'reader_id': request.user.pk,
                      'reader_name': request.user.username})
    request.user.notifications.filter(url=request.path, is_read=False).update(is_read=True)
    history_visible = services.chat_history_visible(match)
    chat_messages = []
    if history_visible:
        for m in help_request.messages.select_related('sender', 'reply_to__sender').prefetch_related('reads__user', 'reactions', 'hidden_by', 'reply_to__hidden_by'):
            if m.is_hidden and m.sender_id != request.user.pk:
                continue
            if any(u.pk == request.user.pk for u in m.hidden_by.all()):
                continue
            info = services.stamp_info(m.stamp)
            m.stamp_emoji, m.stamp_label = info if info else ('', '')
            if m.reply_to_id:
                if any(u.pk == request.user.pk for u in m.reply_to.hidden_by.all()):
                    m.reply_excerpt = '(自分の画面から消したメッセージ)'
                else:
                    m.reply_excerpt = services.reply_excerpt(m.reply_to)
            m.read_count = sum(1 for r in m.reads.all() if r.user_id != m.sender_id)
            m.readers = [{'name': r.user.username, 'at': services.reader_time_label(r.read_at)}
                         for r in sorted((r for r in m.reads.all() if r.user_id != m.sender_id),
                                         key=lambda r: r.read_at)]
            m.readers_json = json.dumps(m.readers, ensure_ascii=False)
            summary = services.reaction_summary(m)
            for entry in summary:
                entry['mine'] = request.user.pk in entry['user_ids']
            m.reaction_list = summary
            chat_messages.append(m)
    members = [help_request.requester] + [m.helper for m in
                                          help_request.matches.exclude(status=Match.Status.CANCELED)
                                          .select_related('helper').order_by('created_at')]
    celebration = None
    if match.status == Match.Status.DONE:
        role = 'requester' if request.user.pk == help_request.requester_id else 'helper'
        celebration = _celebration(request.user, help_request, [match],
                                   f'match-{match.pk}', role)
    return render(request, 'core/chat.html', {
        'match': match, 'help_request': help_request, 'other': match.other_user(request.user),
        'celebration': celebration, 'celebrate_away': bool(celebration),
        'chat_messages': chat_messages, 'chat_open': services.chat_is_open(match), 'form': form,
        'history_visible': history_visible,
        'retention_deadline': services.chat_retention_deadline(match),
        'is_group': help_request.is_group, 'members': members,
        'stamps': [(key, emoji, label) for key, (emoji, label) in services.STAMPS.items()],
    })


def _annotate_chats(user, chats):
    for match in chats:
        match.other = match.other_user(user)
        visible = match.help_request.messages.exclude(is_hidden=True).exclude(hidden_by=user).exclude(is_recalled=True)
        match.last_message = visible.order_by('-created_at').first()
        match.last_preview = services.reply_excerpt(match.last_message) if match.last_message else ''
        match.unread_count = (visible.exclude(sender=user).exclude(reads__user=user).count())


@login_required
@require_POST
def talk_hide(request, pk):
    """トークを自分のメッセージ一覧から消す(相手には影響しない)。"""
    help_request = get_object_or_404(HelpRequest, pk=pk)
    if request.user.pk not in services.chat_participants(help_request):
        raise Http404
    ChatHide.objects.update_or_create(
        user=request.user, help_request=help_request,
        defaults={'created_at': timezone.now()})
    return JsonResponse({'ok': True})


@login_required
def message_list(request):
    chats = services.filter_visible_talks(request.user, services.open_chats(request.user))
    if not chats:
        messages.info(request, '現在はマッチングしていないため、メッセージ機能は使用できません。')
        return redirect('core:help_request_list')
    if len(chats) == 1:
        return redirect('core:chat', pk=chats[0].pk)
    _annotate_chats(request.user, chats)
    person_groups, group_chats = services.group_chats_by_person(request.user, chats)
    return render(request, 'core/message_list.html', {
        'person_groups': person_groups, 'group_chats': group_chats})


@login_required
def message_person(request, username):
    """同じ相手とのトークを依頼ごとに並べるページ。"""
    person = get_object_or_404(User, username=username, is_active=True)
    chats = services.filter_visible_talks(request.user, services.open_chats(request.user))
    _annotate_chats(request.user, chats)
    person_groups, _group_chats = services.group_chats_by_person(request.user, chats)
    group = next((g for g in person_groups if g['person'].pk == person.pk), None)
    if group is None:
        raise Http404
    if len(group['chats']) == 1:
        return redirect('core:chat', pk=group['chats'][0].pk)
    chats_sorted = sorted(
        group['chats'],
        key=lambda c: c.last_message.created_at if c.last_message else c.created_at, reverse=True)
    return render(request, 'core/message_person.html', {'person': person, 'chats': chats_sorted})


# ---------- マイページ・アカウント ----------

@login_required
def points_history(request):
    user = request.user
    transactions = (user.point_transactions
                    .select_related('help_request', 'counterparty')[:100])
    referral_earned = (user.point_transactions.filter(kind=PointTransaction.Kind.REFERRAL)
                       .aggregate(total=Sum('amount'))['total'] or 0)
    return render(request, 'core/points_history.html', {
        'transactions': transactions, 'balance': user.points,
        'total_earned': user.total_earned,
        'credit_limit': services.CREDIT_LIMIT,
        'credit_available': user.points + services.CREDIT_LIMIT,
        'invite_code': services.ensure_invite_code(user),
        'referral_link': request.build_absolute_uri(reverse('account_signup')) + f'?ref={services.ensure_invite_code(user)}',
        'referral_count': user.referrals.count(),
        'referral_earned': referral_earned,
        'referral_reward': services.REFERRAL_REWARD_POINTS,
        'can_register_invite': services.referral_window_open(user),
        'missions': services.mission_states(user),
        'login_bonus_points': services.LOGIN_BONUS_POINTS,
        'login_bonus_today': user.last_login_bonus_date == timezone.localdate()})


@login_required
@require_POST
def register_invite_code(request):
    try:
        referrer = services.register_invite_code(request.user, request.POST.get('code', ''))
    except services.ServiceError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'{referrer.username}さんの招待を登録しました！')
    return redirect('core:profile')


@login_required
@require_POST
def claim_mission(request, key):
    try:
        gained = services.claim_mission(request.user, key)
    except services.ServiceError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'ミッションボーナス +{gained}pt を受け取りました！')
    return redirect('core:points_history')


@login_required
def profile(request):
    user = request.user
    next_level_points = user.level ** 2  # level = floor(sqrt(points)) + 1 の逆算
    prev_level_points = (user.level - 1) ** 2
    span = max(next_level_points - prev_level_points, 1)
    invite_code = services.ensure_invite_code(user)
    return render(request, 'core/profile.html', {
        'invite_code': invite_code,
        'invite_link': request.build_absolute_uri(reverse('account_signup')) + f'?ref={invite_code}',
        'can_register_invite': services.referral_window_open(user),
        'referral_reward': services.REFERRAL_REWARD_POINTS,
        'referral_count': user.referrals.count(),
        'sanctions': Sanction.objects.filter(user=user).active().order_by('-starts_at'),
        'reviews': user.received_reviews.select_related('reviewer').order_by('-created_at')[:3],
        'review_count': user.received_reviews.count(),
        'avg_rating': user.received_reviews.aggregate(a=Avg('rating'))['a'],
        'my_requests': user.requests.order_by('-created_at')[:3],
        'my_helps': user.helps.select_related('help_request').order_by('-created_at')[:3],
        'help_total': user.helps.count(),
        'help_count': user.helps.filter(status=Match.Status.DONE).count(),
        'request_count': user.requests.count(),
        'bases': user.bases.all(),
        'base_form': ActivityBaseForm(),
        'radius': services.RADIUS_METERS,
        'points_to_next': max(next_level_points - user.total_earned, 0),
        'level_progress': 100 if user.level >= 100 else int((user.total_earned - prev_level_points) * 100 / span),
    })


@login_required
def history(request):
    """自分の依頼/お手伝いの全履歴(マイページは最新3件だけにして、残りはここで見る)。"""
    from django.core.paginator import Paginator
    user = request.user
    tab = request.GET.get('tab')
    if tab not in ('requests', 'helps', 'reviews'):
        tab = 'requests'
    if tab == 'requests':
        qs = user.requests.order_by('-created_at')
    elif tab == 'helps':
        qs = user.helps.select_related('help_request', 'help_request__requester').order_by('-created_at')
    else:
        qs = user.received_reviews.select_related('reviewer').order_by('-created_at')
    page = Paginator(qs, 20).get_page(request.GET.get('page'))
    return render(request, 'core/history.html', {
        'tab': tab, 'page': page,
        'request_count': user.requests.count(), 'help_total': user.helps.count(),
        'review_count': user.received_reviews.count(),
    })


@login_required
def profile_edit(request):
    form = ProfileForm(request.POST or None, request.FILES or None, instance=request.user)
    if request.method == 'POST' and form.is_valid():
        user = form.save()
        if (form.cleaned_data.get('photo')
                and user.avatar_status == User.PhotoStatus.REJECTED and user.avatar_reject_reason):
            messages.error(request, f'顔写真は承認されませんでした。{user.avatar_reject_reason}')
        lat, lng = form.cleaned_data.get('latitude'), form.cleaned_data.get('longitude')
        label_ok = True
        if lat is not None and lng is not None:
            # 明示的な保存では、座標が前回と同じでもエリア名を必ず取り直す
            # (過去に取得失敗したまま古いエリア名が残り続けるのを直すため)
            label_ok = services.update_user_location(user, lat, lng, force_relabel=True)
        messages.success(request, 'プロフィールを更新しました。')
        if not label_ok:
            messages.warning(request, '現在地は保存しましたが、エリア名を取得できませんでした。'
                                      '通信状態のよい場所でもう一度保存すると直ります。')
        return redirect('core:profile')
    return render(request, 'core/profile_edit.html', {'form': form})


@login_required
@require_POST
def tour_done(request):
    """使い方ガイドを「確認済み」にする(自動表示を止める)。"""
    if not request.user.tour_done:
        request.user.tour_done = True
        request.user.save(update_fields=['tour_done'])
    return JsonResponse({'ok': True})


@login_required
@require_POST
def review_reply(request, pk):
    """自分が受け取ったレビューへ返信する(編集・削除も同じ口)。"""
    review = get_object_or_404(Review, pk=pk, reviewee=request.user)
    body = request.POST.get('reply', '').strip()[:1000]
    review.reply = body
    review.reply_at = timezone.now() if body else None
    review.save(update_fields=['reply', 'reply_at'])
    messages.success(request, '返信を保存しました。' if body else '返信を削除しました。')
    nxt = request.POST.get('next', '')
    if nxt.startswith('/') and not nxt.startswith('//'):
        return redirect(nxt)
    return redirect('core:profile')


@login_required
def footprints(request):
    """足あと:自分のプロフィールを見た人(最新50件)。"""
    items = (ProfileView.objects.filter(profile_user=request.user)
             .select_related('viewer').order_by('-last_viewed_at')[:50])
    return render(request, 'core/footprints.html', {'items': items})


@login_required
def data_export(request):
    """自分のデータを JSON でダウンロードする。"""
    if request.method == 'POST':
        user = request.user
        my_matches = Match.objects.filter(
            Q(helper=user) | Q(help_request__requester=user)).select_related('help_request', 'helper')
        data = {
            'exported_at': timezone.now().isoformat(),
            'profile': {
                'username': user.username, 'email': user.email,
                'date_joined': user.date_joined.isoformat(),
                'bio': user.bio, 'points': user.points, 'total_earned': user.total_earned,
                'photo_status': user.avatar_status,
            },
            'points_history': [
                {'at': t.created_at.isoformat(), 'amount': t.amount,
                 'balance_after': t.balance_after, 'kind': t.kind, 'description': t.description}
                for t in user.point_transactions.all().order_by('created_at')],
            'my_requests': [
                {'id': r.pk, 'title': r.title, 'status': r.status,
                 'created_at': r.created_at.isoformat(), 'points_cost': r.points_cost}
                for r in user.requests.all().order_by('created_at')],
            'matches': [
                {'id': m.pk, 'request_id': m.help_request_id, 'request_title': m.help_request.title,
                 'role': 'helper' if m.helper_id == user.pk else 'requester',
                 'status': m.status}
                for m in my_matches.order_by('id')],
            'reviews_received': [
                {'from': r.reviewer.username, 'rating': r.rating, 'comment': r.comment,
                 'reply': r.reply, 'at': r.created_at.isoformat()}
                for r in user.received_reviews.select_related('reviewer').order_by('created_at')],
            'reviews_given': [
                {'to': r.reviewee.username, 'rating': r.rating, 'comment': r.comment,
                 'at': r.created_at.isoformat()}
                for r in user.given_reviews.select_related('reviewee').order_by('created_at')],
            'inquiries': [
                {'id': i.pk, 'body': i.body, 'status': i.status,
                 'at': i.created_at.isoformat(),
                 'replies': [{'author': rp.author, 'body': rp.body,
                              'at': rp.created_at.isoformat()} for rp in i.replies.all()]}
                for i in user.inquiries.all().order_by('created_at')],
        }
        response = HttpResponse(json.dumps(data, ensure_ascii=False, indent=2),
                                content_type='application/json; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="suki-match-my-data.json"'
        return response
    return render(request, 'core/data_export.html')


@login_required
def account_break(request):
    """休会(アカウントの一時停止)。ログインはできて、いつでも解除できる。"""
    user = request.user
    error = ''
    if request.method == 'POST':
        if user.is_staff:
            error = 'スタッフのアカウントは休会できません。'
        elif request.POST.get('confirm') != 'yes':
            error = '確認のチェックを入れてください。'
        elif user.has_usable_password() and not user.check_password(request.POST.get('password', '')):
            error = 'パスワードが違います。'
        elif not user.has_usable_password() and request.POST.get('username_check', '').strip() != user.username:
            error = 'ユーザー名が一致しません。'
        if not error:
            error = services.start_break(user)
        if not error:
            messages.success(request, '休会を開始しました。解除するまで、プロフィールは他の人に表示されず、通知も止まります。')
            return redirect('core:account_settings')
    return render(request, 'core/account_break.html', {
        'has_password': user.has_usable_password(),
        'open_request_count': user.requests.filter(status=HelpRequest.Status.OPEN).count(),
        'error': error,
    })


@login_required
def work_qr_code(request, pk):
    """QR表示側:現在のフェーズのQRコード(SVG)を JSON で返す(数秒ごとに更新)。

    ended / completed も一緒に返し、表示側の画面が「読み取られた瞬間」に
    反応してチャット(完了表示)へ進めるようにする。
    """
    match = get_object_or_404(Match.objects.select_related('help_request'), pk=pk)
    state = {'ended': bool(match.work_ended_at),
             'completed': match.status == Match.Status.DONE}
    phase = services.qr_phase_for(match, request.user)
    if phase is None:
        return JsonResponse({'svg': '', **state})
    base = request.build_absolute_uri('/')[:-1]
    return JsonResponse({'svg': services.work_qr_svg(match, phase, base), 'phase': phase, **state})


@login_required
def work_qr_scan(request, token):
    """QR読み取り側:署名トークンを検証し、確認画面→開始/終了を実行する。

    トークン自体の有効時間は15秒と短い(スクリーンショット対策)。開始の
    確認POSTは、読み取り(GET)時にセッションへ控えた記録(3分有効)で担保する。
    """
    parsed = services.parse_work_qr_token(token, max_age=0 if request.method == 'POST' else None)
    if parsed is None:
        return render(request, 'core/work_qr_scan.html',
                      {'error': 'QRコードの有効期限が切れています。相手の画面で新しいQRコードを表示してもらってください。'})
    match_id, phase = parsed
    match = get_object_or_404(Match.objects.select_related('help_request', 'helper'), pk=match_id)
    user = request.user
    if user.pk not in match.participants():
        return render(request, 'core/work_qr_scan.html',
                      {'error': 'このマッチングの参加者ではありません。'})
    if phase == 'start' and user.pk != match.helper_id:
        return render(request, 'core/work_qr_scan.html',
                      {'error': 'この開始用QRコードは、ヘルパーの方が読み取るものです。'})
    if phase == 'end' and user.pk != match.help_request.requester_id:
        return render(request, 'core/work_qr_scan.html',
                      {'error': 'この終了用QRコードは、依頼者の方が読み取るものです。'})
    if phase == 'end' and request.method == 'GET':
        # 終了は確認ボタンを挟まず、読み取りだけで即完了する
        try:
            services.qr_stop_work(match, user)
        except services.ServiceError as e:
            return render(request, 'core/work_qr_scan.html',
                          {'error': e.message if hasattr(e, 'message') else str(e)})
        # 完了(精算)まで進んだかどうかは services 側の自動完了の結果で判断する
        help_request = match.help_request
        help_request.refresh_from_db()
        if help_request.status == HelpRequest.Status.DONE:
            messages.success(request, 'お仕事が完了しました！お疲れさまでした。')
        elif help_request.active_matches.filter(
                work_ended_at__isnull=True, declared_minutes__isnull=True).exists():
            messages.success(request, '作業を終了しました。他の人の作業が終わると完了します。')
        else:
            messages.success(request, '作業を終了しました。お疲れさまでした。')
        return redirect('core:chat', pk=match.pk)
    if request.method == 'POST':
        scanned = request.session.get('work_qr_scanned') or {}
        if not (scanned.get('m') == match.pk and scanned.get('p') == phase
                and scanned.get('exp', 0) > timezone.now().timestamp()):
            return render(request, 'core/work_qr_scan.html',
                          {'error': '確認の有効時間が切れています。もう一度QRコードを読み取ってください。'})
        request.session.pop('work_qr_scanned', None)
        try:
            if phase == 'start':
                services.qr_start_work(match, user)
                messages.success(request, '作業を開始しました。タイマーが動いています。')
            else:
                services.qr_stop_work(match, user)
                messages.success(request, '作業を終了しました。お疲れさまでした。')
        except services.ServiceError as e:
            messages.error(request, e.message if hasattr(e, 'message') else str(e))
        return redirect('core:chat', pk=match.pk)
    # 確認画面を出した時点でセッションに控える(POSTはこの控えでのみ実行できる)
    request.session['work_qr_scanned'] = {
        'm': match.pk, 'p': phase,
        'exp': (timezone.now() + timedelta(minutes=3)).timestamp(),
    }
    return render(request, 'core/work_qr_scan.html', {
        'match': match, 'phase': phase,
        'action_label': '作業を開始する' if phase == 'start' else '作業を終了する',
        'other': match.other_user(user),
    })


@login_required
@require_POST
def account_break_end(request):
    services.end_break(request.user)
    messages.success(request, '休会を解除しました。通常通り利用できます。')
    return redirect('core:account_settings')


@login_required
def account_delete(request):
    """アカウント削除(退会)。本人がパスワード再入力＋確認チェックで実行できる。"""
    from django.contrib.auth import logout
    user = request.user
    in_progress = (
        Match.objects.filter(helper=user, status=Match.Status.IN_PROGRESS).exists()
        or Match.objects.filter(help_request__requester=user,
                                status=Match.Status.IN_PROGRESS).exists()
    )
    open_requests = user.requests.filter(status=HelpRequest.Status.OPEN)
    error = ''
    if request.method == 'POST':
        if user.is_staff:
            error = 'スタッフのアカウントはここからは削除できません。'
        elif in_progress:
            error = '進行中のお手伝いがあります。完了かキャンセルをしてから退会してください。'
        elif request.POST.get('confirm') != 'yes':
            error = '確認のチェックを入れてください。'
        elif user.has_usable_password() and not user.check_password(request.POST.get('password', '')):
            error = 'パスワードが違います。'
        elif not user.has_usable_password() and request.POST.get('username_check', '').strip() != user.username:
            error = 'ユーザー名が一致しません。'
        if not error:
            for hr in list(open_requests):
                try:
                    services.cancel(hr, user, reason='退会による取り下げ')
                except Exception:
                    hr.status = HelpRequest.Status.CANCELED
                    hr.save(update_fields=['status'])
            logout(request)
            user.delete()
            messages.success(request, '退会が完了しました。これまでのご利用ありがとうございました。')
            return redirect('core:help_request_list')
    return render(request, 'core/account_delete.html', {
        'in_progress': in_progress,
        'open_request_count': open_requests.count(),
        'has_password': user.has_usable_password(),
        'error': error,
    })


@login_required
def account_settings(request):
    account_form = AccountForm(request.POST if 'save_account' in request.POST else None, instance=request.user)
    setting = services.notification_setting(request.user)
    notify_form = NotificationSettingForm(request.POST if 'save_notify' in request.POST else None,
                                          instance=setting, prefix='notify')
    for form in (account_form, notify_form):
        if form.is_bound and form.is_valid():
            form.save()
            messages.success(request, '設定を保存しました。')
            return redirect('core:account_settings')
    line_friend_url = (f'https://line.me/R/ti/p/{settings.LINE_OFFICIAL_ACCOUNT_ID}'
                       if settings.LINE_OFFICIAL_ACCOUNT_ID else '')
    return render(request, 'core/account_settings.html', {
        'account_form': account_form, 'notify_form': notify_form,
        'blocked_users': UserBlock.objects.filter(blocker=request.user).select_related('blocked'),
        'line_login_enabled': bool(settings.LINE_LOGIN_CHANNEL_ID),
        'line_linked': bool(request.user.line_user_id),
        'line_friend_url': line_friend_url})


@login_required
def notifications(request):
    items = list(request.user.notifications.all()[:50])
    for n in items:
        n.local_date = timezone.localtime(n.created_at).date()
    request.user.notifications.filter(is_read=False).update(is_read=True)
    today = timezone.localdate()
    return render(request, 'core/notifications.html', {
        'items': items, 'today': today, 'yesterday': today - timedelta(days=1)})


@login_required
@require_POST
def add_base(request):
    form = ActivityBaseForm(request.POST)
    if form.is_valid():
        base = form.save(commit=False)
        base.user = request.user
        base.area_label = area_label_for(base.latitude, base.longitude)
        base.save()
        messages.success(request, f'活動拠点「{base.label}」を登録しました。')
    else:
        messages.error(request, ' '.join(e for errors in form.errors.values() for e in errors))
    return redirect('core:profile')


@login_required
@require_POST
def delete_base(request, pk):
    get_object_or_404(request.user.bases, pk=pk).delete()
    messages.info(request, '活動拠点を削除しました。')
    return redirect('core:profile')


# ---------- 顔写真 ----------

def user_photo(request, pk):
    """顔写真。マッチング成立前の相手にはモザイク版を返す。審査前の写真は本人と運営にだけ見せる。"""
    target = get_object_or_404(User, pk=pk, is_active=True)
    if not target.avatar:
        raise Http404
    is_self_or_staff = request.user.is_authenticated and (request.user.pk == target.pk or request.user.is_staff)
    if not target.photo_approved and not is_self_or_staff:
        raise Http404
    name = target.avatar.name if services.photo_revealed(request.user, target) else images.ensure_mosaic(target.avatar.name)
    response = FileResponse(target.avatar.storage.open(name, 'rb'), content_type='image/jpeg')
    response['Cache-Control'] = 'private, max-age=60'
    return response


# ---------- 公開プロフィール・通報 ----------

def public_profile(request, username):
    target = get_object_or_404(User, username=username, is_active=True)
    viewer = request.user
    if target.is_on_break and not (viewer.is_authenticated
                                   and (viewer.pk == target.pk or viewer.is_staff)):
        raise Http404  # 休会中のプロフィールは他の人には見せない
    if (viewer.is_authenticated and viewer.pk != target.pk
            and viewer.leave_footprints):
        ProfileView.objects.update_or_create(
            viewer=viewer, profile_user=target, date=timezone.localdate(),
            defaults={'last_viewed_at': timezone.now()})
    return render(request, 'core/public_profile.html', {
        'target': target,
        'is_blocked': request.user.is_authenticated and UserBlock.objects.filter(
            blocker=request.user, blocked=target).exists(),
        'skills': target.skills.all(),
        'avg_rating': target.received_reviews.aggregate(a=Avg('rating'))['a'],
        'review_count': target.received_reviews.count(),
        'help_count': target.helps.filter(status=Match.Status.DONE).count(),
        'reviews': target.received_reviews.select_related('reviewer').order_by('-created_at')[:5],
    })


@login_required
@require_POST
def block_toggle(request, username):
    target = get_object_or_404(User, username=username, is_active=True)
    if target.pk == request.user.pk:
        messages.error(request, '自分自身はブロックできません。')
    elif UserBlock.objects.filter(blocker=request.user, blocked=target).exists():
        services.unblock_user(request.user, target)
        messages.success(request, f'{target.username}さんのブロックを解除しました。')
    else:
        services.block_user(request.user, target)
        messages.success(request, f'{target.username}さんをブロックしました。今後お互いにマッチングできなくなります。')
    return redirect('core:public_profile', username=username)


@login_required
@require_POST
def unblock_user(request, username):
    target = get_object_or_404(User, username=username)
    services.unblock_user(request.user, target)
    messages.success(request, f'{target.username}さんのブロックを解除しました。')
    return redirect('core:account_settings')


@login_required
def report_user(request, username):
    target = get_object_or_404(User, username=username)

    def _safe_pk(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    help_request = HelpRequest.objects.filter(pk=_safe_pk(request.GET.get('request'))).first()
    if help_request is not None and request.user.pk not in services.chat_participants(help_request):
        help_request = None  # 通報者と無関係な依頼は紐付けない
    message = Message.objects.filter(pk=_safe_pk(request.GET.get('message')), sender=target).select_related(
        'match__help_request').first()
    if message is not None:
        if message.help_request_id is not None:
            in_conversation = request.user.pk in services.chat_participants(message.help_request)
        else:
            in_conversation = request.user.pk in message.match.participants()
        if not in_conversation:
            message = None
    form = ReportForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        done = _run(request, lambda: services.file_report(
            request.user, target, form.cleaned_data['category'], form.cleaned_data['detail'],
            help_request=help_request, message=message),
            '通報を受け付けました。運営が内容を確認します。')
        if done:
            return redirect('core:public_profile', username=username)
    return render(request, 'core/report_form.html', {
        'form': form, 'target': target, 'help_request': help_request, 'reported_message': message})


# ---------- 統計・API ----------

def stats(request):
    areas = services.top_areas()
    area = request.GET.get('area', '')
    counts = services.hourly_stats(area)
    peak = max(counts) or 1
    return render(request, 'core/stats.html', {
        'areas': areas, 'area': area, 'total': sum(counts),
        'hours': [{'hour': h, 'count': c, 'pct': int(c * 100 / peak)} for h, c in enumerate(counts)],
    })


@login_required
@login_required
def request_image(request, pk):
    """依頼の写真。ログイン済みユーザーに配信(ゴーストBan中は関係者のみ)。"""
    help_request = get_object_or_404(HelpRequest, pk=pk)
    if not help_request.image:
        raise Http404
    user = request.user
    if help_request.requester.is_shadow_banned and not (
            user.is_staff or user.pk == help_request.requester_id
            or help_request.matches.filter(helper=user).exists()):
        raise Http404
    response = FileResponse(help_request.image.storage.open(help_request.image.name, 'rb'),
                            content_type='image/jpeg')
    response['Cache-Control'] = 'private, max-age=300'
    return response


@login_required
def chat_image(request, pk):
    """チャットの写真。参加者(と運営)にだけ配信する。"""
    message = get_object_or_404(Message, pk=pk)
    if not message.image:
        raise Http404
    if not request.user.is_staff:
        if message.help_request_id is not None:
            allowed = request.user.pk in services.chat_participants(message.help_request)
        else:
            allowed = request.user.pk in message.match.participants()
        if not allowed:
            raise Http404
    response = FileResponse(message.image.storage.open(message.image.name, 'rb'), content_type='image/jpeg')
    response['Cache-Control'] = 'private, max-age=300'
    return response


@login_required
def area_label_api(request):
    """座標 → 大まかな地名(現在地ボタンの入力欄表示用)。"""
    try:
        lat, lng = float(request.GET['lat']), float(request.GET['lng'])
    except (KeyError, TypeError, ValueError):
        return JsonResponse({'label': ''})
    return JsonResponse({'label': area_label_for(lat, lng)})


# ---------- 顔写真の自動審査API(Muse の見張り用、トークン認証) ----------

def _photo_review_token_ok(request):
    import hmac
    expected = settings.PHOTO_REVIEW_TOKEN
    provided = request.headers.get('X-Review-Token', '')
    return bool(expected) and hmac.compare_digest(
        provided.encode('utf-8', 'ignore'), expected.encode())


def _pending_photo_users():
    return (User.objects.filter(avatar_status=User.PhotoStatus.PENDING)
            .exclude(avatar='').order_by('pk'))


def photo_review_digest(request):
    """審査待ちの件数とフィンガープリント(公開)。見張りスクリプトが
    トークンなしで「新しい審査待ちが出たか」だけを確認するために使う。"""
    import hashlib
    users = list(_pending_photo_users())
    fingerprint = '|'.join(f'{u.pk}:{u.avatar.name}' for u in users)
    digest = hashlib.sha256(fingerprint.encode()).hexdigest()
    flags = list(DuplicatePhotoFlag.objects.filter(acknowledged_at__isnull=True)
                 .values_list('pk', 'user_id', 'matched_user_id'))
    flags_fingerprint = '|'.join(f'{pk}:{uid}:{mid}' for pk, uid, mid in flags)
    open_inquiries = list(Inquiry.objects.filter(status=Inquiry.Status.OPEN)
                          .values_list('pk', 'updated_at'))
    inquiries_fingerprint = '|'.join(f'{pk}:{ts.isoformat()}' for pk, ts in open_inquiries)
    return JsonResponse({'count': len(users), 'digest': digest,
                         'flags': len(flags),
                         'flags_digest': hashlib.sha256(flags_fingerprint.encode()).hexdigest(),
                         'inquiries': len(open_inquiries),
                         'inquiries_digest': hashlib.sha256(inquiries_fingerprint.encode()).hexdigest()})


@csrf_exempt
@require_GET
def photo_review_pending(request):
    if not _photo_review_token_ok(request):
        return JsonResponse({'error': 'unauthorized'}, status=403)
    return JsonResponse({'pending': [
        {'user_id': u.pk, 'username': u.username, 'photo_name': u.avatar.name}
        for u in _pending_photo_users()]})


@csrf_exempt
@require_GET
def photo_review_photo(request, user_id):
    if not _photo_review_token_ok(request):
        return JsonResponse({'error': 'unauthorized'}, status=403)
    flagged = DuplicatePhotoFlag.objects.filter(user=OuterRef('pk'), acknowledged_at__isnull=True)
    visible = (User.objects.exclude(avatar='')
               .filter(Q(avatar_status__in=(User.PhotoStatus.PENDING, User.PhotoStatus.APPROVED))
                       | Q(Exists(flagged))))
    user = visible.filter(pk=user_id).first()
    if user is None:
        return JsonResponse({'error': 'not available'}, status=404)
    import mimetypes
    content_type = mimetypes.guess_type(user.avatar.name)[0] or 'image/jpeg'
    with user.avatar.open('rb') as fh:
        data = fh.read()
    return HttpResponse(data, content_type=content_type)


@csrf_exempt
@require_POST
def photo_review_decision(request, user_id):
    if not _photo_review_token_ok(request):
        return JsonResponse({'error': 'unauthorized'}, status=403)
    user = _pending_photo_users().filter(pk=user_id).first()
    if user is None:
        return JsonResponse({'error': 'not pending'}, status=404)
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'bad json'}, status=400)
    decision = payload.get('decision')
    if decision not in ('approve', 'reject'):
        return JsonResponse({'error': 'decision must be approve or reject'}, status=400)
    services.review_photo(user, decision == 'approve', str(payload.get('reason', ''))[:200])
    return JsonResponse({'ok': True, 'user_id': user.pk, 'decision': decision})


@csrf_exempt
@require_GET
def photo_review_flags(request):
    """未確認の写真重複フラグ(見張りが Matsushita へ報告するために使う)。"""
    if not _photo_review_token_ok(request):
        return JsonResponse({'error': 'unauthorized'}, status=403)
    flags = (DuplicatePhotoFlag.objects.filter(acknowledged_at__isnull=True)
             .select_related('user', 'matched_user').order_by('pk'))
    return JsonResponse({'flags': [
        {'flag_id': f.pk, 'user_id': f.user_id, 'username': f.user.username,
         'matched_user_id': f.matched_user_id, 'matched_username': f.matched_user.username,
         'distance': f.distance, 'created_at': f.created_at.isoformat()}
        for f in flags]})


@csrf_exempt
@require_POST
def photo_review_flag_ack(request, flag_id):
    if not _photo_review_token_ok(request):
        return JsonResponse({'error': 'unauthorized'}, status=403)
    updated = (DuplicatePhotoFlag.objects.filter(pk=flag_id, acknowledged_at__isnull=True)
               .update(acknowledged_at=timezone.now()))
    if not updated:
        return JsonResponse({'error': 'not found'}, status=404)
    return JsonResponse({'ok': True, 'flag_id': flag_id})


@csrf_exempt
@require_GET
def photo_review_approved(request):
    """承認済みユーザーの一覧(審査時の同一人物チェック用)。"""
    if not _photo_review_token_ok(request):
        return JsonResponse({'error': 'unauthorized'}, status=403)
    users = (User.objects.filter(avatar_status=User.PhotoStatus.APPROVED)
             .exclude(avatar='').order_by('pk'))
    return JsonResponse({'approved': [
        {'user_id': u.pk, 'username': u.username} for u in users]})


# ---------- 運営: アカウント切替(テスト表示) ----------

def _set_session_user(request, user):
    """ログインシグナルを発火させずにセッションのユーザーを差し替える。
    (切替のたびにログインボーナス等が動かないようにするため)"""
    request.session.cycle_key()
    request.session['_auth_user_id'] = str(user.pk)
    request.session['_auth_user_backend'] = 'django.contrib.auth.backends.ModelBackend'
    request.session['_auth_user_hash'] = user.get_session_auth_hash()


@login_required
def staff_switch(request):
    """アカウント切替のユーザー一覧。スーパーユーザー本人のときだけ。"""
    if request.session.get('impersonator_id') or not request.user.is_superuser:
        return HttpResponseForbidden('権限がありません。')
    q = request.GET.get('q', '').strip()
    users = User.objects.filter(is_active=True).exclude(pk=request.user.pk).order_by('-date_joined')
    if q:
        users = users.filter(username__icontains=q)
    return render(request, 'core/staff_switch.html', {'users': users[:50], 'q': q})


@login_required
@require_POST
def staff_switch_to(request, user_id):
    if request.session.get('impersonator_id') or not request.user.is_superuser:
        return HttpResponseForbidden('権限がありません。')
    target = get_object_or_404(User, pk=user_id, is_active=True)
    if target.is_superuser:
        messages.error(request, '管理者アカウントには切り替えできません。')
        return redirect('core:staff_switch')
    admin = request.user
    _set_session_user(request, target)
    request.session['impersonator_id'] = admin.pk
    services.notify(admin, 'staff_switch',
                    f'アカウント切替を開始しました: {target.username} として表示中',
                    reverse('core:help_request_list'))
    messages.info(request, f'{target.username} さんとして表示しています（テスト表示中）。')
    return redirect('core:help_request_list')


@login_required
@require_POST
def staff_switch_back(request):
    admin_id = request.session.get('impersonator_id')
    if not admin_id:
        return redirect('core:help_request_list')
    admin = User.objects.filter(pk=admin_id, is_superuser=True, is_active=True).first()
    if admin is None:
        return redirect('core:help_request_list')
    _set_session_user(request, admin)
    request.session.pop('impersonator_id', None)
    messages.success(request, '管理者アカウントに戻りました。')
    return redirect('core:help_request_list')


# ---------- FAQ / サポートbot / お問い合わせ ----------

def faq_page(request):
    from .faq_data import FAQS
    categories = []
    for entry in FAQS:
        if not categories or categories[-1][0] != entry['category']:
            categories.append((entry['category'], []))
        categories[-1][1].append(entry)
    return render(request, 'core/faq.html', {'categories': categories})


@login_required
def support_page(request):
    from .faq_data import FAQS
    inquiries = request.user.inquiries.all()[:20]
    quick = [f for f in FAQS if f['id'] in (
        'points-not-enough', 'photo-review', 'notifications', 'how-to-request', 'chat-retention')]
    return render(request, 'core/support.html', {'inquiries': inquiries, 'quick_faqs': quick})


@login_required
@require_POST
def support_ask(request):
    from .faq_data import FAQS, match_faq
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'bad json'}, status=400)
    question = str(payload.get('question', '')).strip()[:500]
    if not question:
        return JsonResponse({'error': 'question required'}, status=400)
    entry, _score = match_faq(question)
    SupportQuestion.objects.create(
        user=request.user, question=question, matched_faq=entry['id'] if entry else '')
    if entry is None:
        popular = [{'id': f['id'], 'question': f['question']} for f in FAQS[:4]]
        return JsonResponse({'matched': False, 'suggestions': popular})
    return JsonResponse({'matched': True, 'faq_id': entry['id'],
                         'question': entry['question'], 'answer': entry['answer']})


@login_required
def inquiry_create(request):
    if request.method == 'POST':
        body = request.POST.get('body', '').strip()
        if body:
            inquiry = Inquiry.objects.create(user=request.user, body=body[:5000])
            messages.success(request, 'お問い合わせを送りました。回答があると通知でお知らせします。')
            return redirect('core:inquiry_detail', pk=inquiry.pk)
        messages.error(request, '内容を入力してください。')
    return render(request, 'core/inquiry_form.html')


@login_required
def inquiry_detail(request, pk):
    inquiry = get_object_or_404(Inquiry, pk=pk, user=request.user)
    if request.method == 'POST':
        body = request.POST.get('body', '').strip()
        if body:
            InquiryReply.objects.create(inquiry=inquiry, author_kind=InquiryReply.Author.USER,
                                        body=body[:5000])
            if inquiry.status != Inquiry.Status.OPEN:
                inquiry.status = Inquiry.Status.OPEN
                inquiry.save(update_fields=['status', 'updated_at'])
            messages.success(request, 'メッセージを送りました。')
            return redirect('core:inquiry_detail', pk=inquiry.pk)
    return render(request, 'core/inquiry_detail.html',
                  {'inquiry': inquiry, 'replies': inquiry.replies.all()})


# --- お問い合わせ自動応答API(トークン認証。digest は写真審査と共用) ---

@login_required
@require_POST
def message_hide(request, pk):
    """メッセージを自分の画面からだけ消す(相手には残る)。"""
    message = get_object_or_404(Message, pk=pk)
    help_request = message.help_request or message.match.help_request
    if request.user.pk not in services.chat_participants(help_request):
        raise Http404
    message.hidden_by.add(request.user)
    return JsonResponse({'ok': True})


@login_required
@require_POST
def message_recall(request, pk):
    """自分のメッセージの送信を取り消す(相手の画面からも消える)。"""
    message = get_object_or_404(Message, pk=pk, sender=request.user)
    if not message.is_recalled:
        message.is_recalled = True
        message.save(update_fields=['is_recalled'])
        services.broadcast_message_recalled(message)
    return JsonResponse({'ok': True})


@csrf_exempt
@require_GET
def support_inquiries_recent(request):
    if not _photo_review_token_ok(request):
        return JsonResponse({'error': 'unauthorized'}, status=403)
    inquiries = Inquiry.objects.select_related('user').order_by('-created_at')[:20]
    return JsonResponse({'inquiries': [
        {'id': q.pk, 'username': q.user.username, 'status': q.status, 'body': q.body,
         'created_at': q.created_at.isoformat()} for q in inquiries]})


@csrf_exempt
@require_GET
def support_inquiries_pending(request):
    if not _photo_review_token_ok(request):
        return JsonResponse({'error': 'unauthorized'}, status=403)
    inquiries = (Inquiry.objects.filter(status=Inquiry.Status.OPEN)
                 .select_related('user').prefetch_related('replies').order_by('created_at'))
    return JsonResponse({'inquiries': [
        {'id': q.pk, 'username': q.user.username, 'body': q.body,
         'created_at': q.created_at.isoformat(),
         'replies': [{'author': r.author_kind, 'body': r.body} for r in q.replies.all()]}
        for q in inquiries]})


@csrf_exempt
@require_POST
def support_inquiry_reply(request, pk):
    if not _photo_review_token_ok(request):
        return JsonResponse({'error': 'unauthorized'}, status=403)
    inquiry = get_object_or_404(Inquiry, pk=pk)
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'bad json'}, status=400)
    body = str(payload.get('body', '')).strip()
    if not body:
        return JsonResponse({'error': 'body required'}, status=400)
    author = (InquiryReply.Author.OPERATOR if payload.get('author') == 'operator'
              else InquiryReply.Author.BOT)
    InquiryReply.objects.create(inquiry=inquiry, author_kind=author, body=body[:5000])
    inquiry.status = Inquiry.Status.ANSWERED
    inquiry.save(update_fields=['status', 'updated_at'])
    services.notify(inquiry.user, 'inquiry_reply', 'お問い合わせに回答が届きました',
                    reverse('core:inquiry_detail', kwargs={'pk': inquiry.pk}))
    return JsonResponse({'ok': True, 'inquiry_id': inquiry.pk})


@csrf_exempt
@require_POST
def support_inquiry_escalate(request, pk):
    if not _photo_review_token_ok(request):
        return JsonResponse({'error': 'unauthorized'}, status=403)
    updated = (Inquiry.objects.filter(pk=pk, status=Inquiry.Status.OPEN)
               .update(status=Inquiry.Status.ESCALATED, updated_at=timezone.now()))
    if not updated:
        return JsonResponse({'error': 'not open'}, status=404)
    return JsonResponse({'ok': True, 'inquiry_id': pk})


@login_required
def place_search_api(request):
    """住所・地名・駅名・郵便番号 → 場所候補(近い順)。場所ピッカー用。"""
    query = request.GET.get('q', '').strip()
    if not query:
        return JsonResponse({'results': []})
    try:
        base_lat = float(request.GET['lat'])
        base_lng = float(request.GET['lng'])
    except (KeyError, TypeError, ValueError):
        base_lat = base_lng = None
    results = geocoding.search_places(query, base_lat, base_lng)
    return JsonResponse({'results': results})


def skill_search(request):
    results = skills.search(request.GET.get('q', ''))
    return JsonResponse({'results': [{'name': s.name, 'official': s.is_official, 'similar': s.is_similar}
                                     for s in results]})



@require_POST
def password_check_api(request):
    """パスワード入力中の要件チェック用(登録・変更フォームのライブ表示)。
    受け取ったパスワードは保存も記録もしない。判定は登録時と同じ Django のバリデータで行う。"""
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'invalid'}, status=400)
    password = payload.get('password') or ''
    if not isinstance(password, str) or len(password) > 256:
        return JsonResponse({'error': 'invalid'}, status=400)
    if request.user.is_authenticated:
        user = request.user
    else:
        user = User(username=str(payload.get('username') or '')[:150],
                               email=str(payload.get('email') or '')[:254], first_name='', last_name='')
    keys = {'MinimumLengthValidator': 'length', 'NumericPasswordValidator': 'not_numeric',
            'CommonPasswordValidator': 'not_common', 'UserAttributeSimilarityValidator': 'not_similar'}
    result = {}
    for validator in get_default_password_validators():
        key = keys.get(type(validator).__name__)
        if not key:
            continue
        try:
            validator.validate(password, user)
            result[key] = True
        except ValidationError:
            result[key] = False
    return JsonResponse(result)


# ---------- 運用 ----------

def healthz(request):
    """ホスティング(Render)の死活確認用。"""
    return HttpResponse('ok', content_type='text/plain')


@csrf_exempt
@require_POST
def run_tasks(request):
    """期限切れの締め切りやチャット履歴の削除など。GitHub Actions などから合言葉つきで定期的に呼ぶ。"""
    token = request.headers.get('X-Tasks-Token', '')
    if not settings.TASKS_TOKEN or not constant_time_compare(token, settings.TASKS_TOKEN):
        return HttpResponseForbidden('forbidden')
    return JsonResponse({'auto_canceled': services.auto_cancel_stale_matches(),
                         'expired': services.expire_requests(),
                         'purged_messages': services.purge_expired_chat_messages(),
                         'reminded': services.send_schedule_reminders(),
                         'referral_rewards': services.process_referral_rewards()})


def csrf_failure(request, reason=''):
    """CSRF検証に失敗したときに表示する案内画面(デフォルトの403画面の代わり)。

    メール認証コード送信直後の二重送信などで発生しうるため、認証が完了して
    いる可能性があることを伝えてログインへ誘導する。
    """
    return render(request, 'core/csrf_failure.html', status=403)


def too_many_requests(request, exception=None):
    """429(短時間にリクエストが多すぎる)のときに表示する案内画面。

    allauth のレート制限などが返すデフォルトの英語画面の代わりに使う。
    """
    return render(request, 'core/429.html', status=429)


def pwa_manifest(request):
    """PWAマニフェスト(ホーム画面に追加したときの名前・アイコンなど)。"""
    return JsonResponse({
        'name': 'suki-match',
        'short_name': 'suki-match',
        'description': 'スキマ時間で、近くの困りごとをお手伝いするマッチングサービス',
        'lang': 'ja',
        'id': '/',
        'start_url': '/',
        'scope': '/',
        'display': 'standalone',
        'background_color': '#4c8b6b',
        'theme_color': '#4c8b6b',
        'icons': [
            {'src': static('core/icons/icon-192.png'), 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
            {'src': static('core/icons/icon-512.png'), 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
            {'src': static('core/icons/icon-maskable-512.png'), 'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
        ],
    }, content_type='application/manifest+json')


def service_worker(request):
    """最小の Service Worker(ホーム画面への追加に必要)。ページは常にネットワークから取得する。"""
    js = ("self.addEventListener('install', function () { self.skipWaiting(); });\n"
          "self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });\n"
          "self.addEventListener('push', function (e) {\n"
          "    var d = {}; try { d = e.data.json(); } catch (err) {}\n"
          "    e.waitUntil(self.registration.showNotification(d.title || '', {\n"
          "        body: d.body || '', icon: '/static/core/icons/icon-192.png',\n"
          "        data: { url: d.url || '/' } }));\n"
          "});\n"
          "self.addEventListener('notificationclick', function (e) {\n"
          "    e.notification.close();\n"
          "    var url = (e.notification.data && e.notification.data.url) || '/';\n"
          "    e.waitUntil(clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (list) {\n"
          "        for (var i = 0; i < list.length; i++) {\n"
          "            if ('focus' in list[i]) { list[i].navigate(url); return list[i].focus(); }\n"
          "        }\n"
          "        return clients.openWindow(url);\n"
          "    }));\n"
          "});\n"
          "self.addEventListener('fetch', function (e) {\n"
          "    if (e.request.method !== 'GET') { return; }\n"
          "    e.respondWith(fetch(e.request));\n"
          "});\n")
    response = HttpResponse(js, content_type='application/javascript')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache'
    return response



@login_required
@require_POST
def message_react(request, pk):
    """チャットメッセージへのリアクション付け外し(WebSocketが使えない環境向け)。"""
    message = get_object_or_404(Message, pk=pk)
    try:
        payload = json.loads(request.body or b'{}')
    except ValueError:
        payload = {}
    try:
        services.toggle_reaction(message, request.user, str(payload.get('emoji') or ''))
        error = None
    except services.ServiceError as exc:
        error = str(exc)
    summary = services.reaction_summary(message)
    for entry in summary:
        entry['mine'] = request.user.pk in entry['user_ids']
    return JsonResponse({'ok': error is None, 'reactions': summary})


@login_required
@require_POST
def push_subscribe(request):
    """Web Push の購読情報を保存する。"""
    try:
        payload = json.loads(request.body or b'{}')
        endpoint = str(payload['endpoint'])[:500]
        keys = payload['keys']
        p256dh, auth = str(keys['p256dh'])[:200], str(keys['auth'])[:100]
    except (ValueError, KeyError, TypeError, AttributeError):
        return JsonResponse({'ok': False}, status=400)
    existing = PushSubscription.objects.filter(endpoint=endpoint).first()
    if existing is not None and existing.user_id != request.user.pk:
        return JsonResponse({'ok': False}, status=409)  # 他人の購読は付け替えない
    PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={'user': request.user, 'p256dh': p256dh, 'auth': auth,
                  'user_agent': request.META.get('HTTP_USER_AGENT', '')[:200]})
    return JsonResponse({'ok': True})


@login_required
@require_POST
def push_unsubscribe(request):
    try:
        payload = json.loads(request.body or b'{}')
        endpoint = str(payload['endpoint'])[:500]
    except (ValueError, KeyError, TypeError, AttributeError):
        return JsonResponse({'ok': False}, status=400)
    PushSubscription.objects.filter(user=request.user, endpoint=endpoint).delete()
    return JsonResponse({'ok': True})


# ---------- LINE Webhook ----------

@csrf_exempt
@require_POST
def line_webhook(request):
    """LINE 公式アカウントの Webhook。チャットでの操作は line_chat に委譲する。"""
    if not line_api.verify_signature(request.body, request.headers.get('X-Line-Signature', '')):
        return HttpResponseForbidden('invalid signature')
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return HttpResponseForbidden('invalid body')
    for event in payload.get('events', []):
        event_type = event.get('type')
        line_user_id = (event.get('source') or {}).get('userId', '')
        reply_token = event.get('replyToken', '')
        user = User.objects.filter(line_user_id=line_user_id).first() if line_user_id else None
        if event_type == 'unfollow' and line_user_id:
            User.objects.filter(line_user_id=line_user_id).update(line_user_id='')
        elif event_type == 'follow':
            line_api.send_reply(reply_token,
                                '友だち追加ありがとうございます！\n'
                                '下のメニューから、依頼したり・探したりできます。\n'
                                '通知を受け取るには、suki-match の「アカウント設定」から LINE 連携をしてください。\n'
                                f'{settings.SITE_URL}/me/settings/')
        elif event_type == 'message':
            message = event.get('message') or {}
            if message.get('type') == 'text':
                line_chat.handle_message(user, message.get('text', ''), reply_token)
            elif message.get('type') == 'location':
                line_chat.handle_location(user, message.get('latitude'), message.get('longitude'), reply_token)
        elif event_type == 'postback':
            line_chat.handle_postback(user, (event.get('postback') or {}).get('data', ''), reply_token)
    return HttpResponse('OK')


@staff_member_required
def line_richmenu_setup(request):
    """リッチメニューを LINE 側に登録する（スタッフ用・1回だけ実行すればよい）。"""
    result = None
    if request.method == 'POST':
        image_path = finders.find('core/line/richmenu.png')
        if not image_path:
            result = 'メニュー画像が見つかりませんでした。'
        elif not line_api.messaging_configured():
            result = 'LINE Messaging API が未設定のため実行できません。'
        else:
            with open(image_path, 'rb') as fh:
                result = line_api.setup_rich_menu(fh.read())
    return render(request, 'core/line_richmenu_setup.html', {'result': result})


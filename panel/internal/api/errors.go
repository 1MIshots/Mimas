package api

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"math"
	"net/http"
	"strconv"
	"time"

	"github.com/jackc/pgx/v5/pgconn"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/alerts"
	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/entitlements"
	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/page"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

// apiError is one entry of the error catalog (ADR-0023 п.17, §14.7 ТЗ): a
// stable code, its status, a text and the next action in Russian and
// English. An error reply can only be built from an entry, so every code
// the API returns is in the catalog by construction; the tests check that
// every entry is complete.
type apiError struct {
	Code           string
	Status         int
	RU, EN         string
	NextRU, NextEN string
}

var catalog = map[string]*apiError{}

func define(code string, status int, ru, en, nextRU, nextEN string) *apiError {
	if _, dup := catalog[code]; dup {
		panic("api: duplicate error code " + code)
	}
	e := &apiError{Code: code, Status: status, RU: ru, EN: en, NextRU: nextRU, NextEN: nextEN}
	catalog[code] = e
	return e
}

var (
	codeInternal = define("internal_error", http.StatusInternalServerError,
		"Внутренняя ошибка панели.", "Internal error of the panel.",
		"Повторите позже. Если ошибка повторяется, сообщите администратору correlation_id.", "Try again later. If it repeats, give the correlation_id to the administrator.")
	codeTooLarge = define("too_large", http.StatusRequestEntityTooLarge,
		"Тело запроса слишком большое.", "The request body is too large.",
		"Уменьшите запрос.", "Send a smaller request.")
	codeBadRequest = define("bad_request", http.StatusBadRequest,
		"Запрос составлен неверно.", "The request is invalid.",
		"Исправьте запрос по подсказке в message.", "Correct the request as the message says.")
	codeUnauthenticated = define("unauthenticated", http.StatusUnauthorized,
		"Нужен вход.", "Authentication is required.",
		"Войдите снова.", "Log in again.")
	codeInvalidCredentials = define("invalid_credentials", http.StatusUnauthorized,
		"Неверное имя или пароль.", "Invalid username or password.",
		"Проверьте имя и пароль.", "Check the username and the password.")
	codeLocked = define("locked", http.StatusTooManyRequests,
		"Слишком много неудачных попыток входа.", "Too many failed logins.",
		"Подождите время из Retry-After и попробуйте снова.", "Wait for the Retry-After time and try again.")
	codeBusy = define("busy", http.StatusServiceUnavailable,
		"Панель занята проверкой паролей.", "The panel is busy checking passwords.",
		"Повторите через секунду.", "Try again in a second.")
	codeForbidden = define("forbidden", http.StatusForbidden,
		"Это действие не разрешено вашей роли или ключу.", "This action is not allowed for your role or token.",
		"Обратитесь к администратору панели.", "Ask an administrator of the panel.")
	codeNotFound = define("not_found", http.StatusNotFound,
		"Не найдено.", "Not found.",
		"Проверьте адрес и идентификатор.", "Check the address and the identifier.")
	codeMethodNotAllowed = define("method_not_allowed", http.StatusMethodNotAllowed,
		"Этот адрес не принимает такой метод.", "This address does not accept this method.",
		"Используйте метод из заголовка Allow.", "Use a method from the Allow header.")
	codeEventReused = define("event_id_reused", http.StatusConflict,
		"Этот event_id уже использован с другим содержимым.", "This event_id was already used with other content.",
		"Отправьте событие с новым event_id.", "Send the event with a new event_id.")
	codeExists = define("exists", http.StatusConflict,
		"Такой объект уже есть.", "Such an object already exists.",
		"Выберите другое имя.", "Choose another name.")
	codeUnsupported = define("unsupported_by_node", http.StatusConflict,
		"Нода не поддерживает эту команду.", "The node does not support this command.",
		"Обновите агента ноды или выберите другую команду.", "Update the node's agent or choose another command.")
	codeQueueFull = define("queue_full", http.StatusTooManyRequests,
		"Очередь команд ноды заполнена.", "The node's command queue is full.",
		"Подождите, пока нода выполнит команды, и повторите.", "Wait until the node finishes its commands and try again.")
	codeConflict = define("conflict", http.StatusConflict,
		"Состояние изменилось или не позволяет это действие.", "The state changed or does not allow this action.",
		"Обновите данные и повторите.", "Reload and try again.")
	codeControlOff = define("control_not_configured", http.StatusServiceUnavailable,
		"Канал управления нодами не настроен.", "The node control endpoint is not configured.",
		"Добавьте блок control в настройки панели.", "Add the control block to the panel settings.")
	codeAlreadySetUp = define("already_set_up", http.StatusConflict,
		"Первый администратор уже создан.", "The first administrator already exists.",
		"Войдите под существующей учётной записью.", "Log in with the existing account.")
	codeConfirmationRequired = define("confirmation_required", http.StatusForbidden,
		"Опасная операция требует свежего подтверждения кодом TOTP в этой сессии.",
		"A dangerous operation needs a fresh confirmation with a TOTP code in this session.",
		"Подтвердите сессию кодом из приложения (POST /api/v1/sessions/current/confirmation) и повторите в течение пяти минут.",
		"Confirm the session with a code from the app (POST /api/v1/sessions/current/confirmation) and repeat within five minutes.")
	codeSecondFactorRequired = define("second_factor_required", http.StatusForbidden,
		"Вход не завершён: нужен код TOTP.", "The login is not finished: a TOTP code is needed.",
		"Введите код из приложения или код восстановления (POST /api/v1/sessions/current/second-factor).",
		"Enter the code from the app or a recovery code (POST /api/v1/sessions/current/second-factor).")
	codeEnrollmentRequired = define("totp_enrollment_required", http.StatusForbidden,
		"Сначала включите TOTP: в этой сессии можно только это.", "Enable TOTP first: this session may do only that.",
		"Получите ключ (POST /api/v1/me/totp/enrollment) и подтвердите его кодом (POST /api/v1/me/totp/enrollment/confirm).",
		"Get the key (POST /api/v1/me/totp/enrollment) and confirm it with a code (POST /api/v1/me/totp/enrollment/confirm).")
	codeInvalidCode = define("invalid_code", http.StatusUnauthorized,
		"Код неверный, уже использован или устарел.", "The code is wrong, already used or out of time.",
		"Дождитесь следующего кода в приложении и введите его.", "Wait for the next code in the app and enter it.")
	codeTOTPEnabled = define("totp_already_enabled", http.StatusConflict,
		"TOTP у этой учётной записи уже включён.", "TOTP is already enabled for this account.",
		"Войдите снова и введите код из приложения.", "Log in again and enter the code from the app.")
	codeNoEnrollment = define("no_totp_enrollment", http.StatusConflict,
		"Нет начатого включения TOTP или его срок истёк.", "No TOTP enrollment is pending, or it expired.",
		"Начните заново: POST /api/v1/me/totp/enrollment.", "Start again: POST /api/v1/me/totp/enrollment.")
	codeTOTPRequired = define("totp_required", http.StatusConflict,
		"Последний действующий администратор не может отключить TOTP.", "The last active administrator cannot turn TOTP off.",
		"Замените ключ TOTP вместо отключения или назначьте другого администратора.", "Enroll a new TOTP seed instead, or make another account an administrator.")
	codeCSRF = define("csrf_failed", http.StatusForbidden,
		"Запрос не прошёл защиту от подделки (CSRF).", "The request failed the CSRF check.",
		"Обновите страницу админки и повторите действие из неё.", "Reload the admin page and repeat the action from it.")
	codeHostNotAllowed = define("host_not_allowed", http.StatusForbidden,
		"Запрос пришёл не на адрес админки.", "The request did not come to the admin address.",
		"Откройте админку по её адресу.", "Open the admin by its address.")
	codeAddressNotAllowed = define("address_not_allowed", http.StatusForbidden,
		"Адрес клиента не входит в список разрешённых.", "The client address is not on the allowed list.",
		"Проверьте integration.allowed_ips в настройках панели.", "Check integration.allowed_ips in the panel settings.")
	codeForwardedFor = define("forwarded_for_invalid", http.StatusBadRequest,
		"Запрос от доверенного прокси без верного X-Forwarded-For.", "A request from a trusted proxy without a valid X-Forwarded-For.",
		"Настройте прокси так, чтобы он передавал адрес клиента в X-Forwarded-For.", "Make the proxy pass the client address in X-Forwarded-For.")
	codeAlertChanged = define("alert_changed", http.StatusConflict,
		"Событие повторилось после того, как вы его открыли.", "The alert occurred again after you opened it.",
		"Обновите список «Требует внимания», посмотрите новое повторение и отметьте снова.",
		"Reload the needs-attention list, look at the new occurrence and mark it again.")
	codeRateLimited = define("rate_limited", http.StatusTooManyRequests,
		"Слишком много запросов: превышен предел частоты.", "Too many requests: a rate limit is exceeded.",
		"Подождите время из Retry-After и попробуйте снова.", "Wait for the Retry-After time and try again.")
	codeAmbiguous = define("ambiguous_credentials", http.StatusBadRequest,
		"В запросе сразу cookie сессии и заголовок Authorization.", "The request carries both a session cookie and an Authorization header.",
		"Используйте один способ входа.", "Use one way of authentication.")
	codeWebDisabled = define("web_sessions_disabled", http.StatusForbidden,
		"Вход через браузер не настроен.", "Browser sessions are not configured.",
		"Добавьте web_origins в настройки панели.", "Add web_origins to the panel settings.")
	codeLastAdministrator = define("last_administrator", http.StatusConflict,
		"Нельзя отключить или понизить последнего действующего администратора.", "The last active administrator cannot be disabled or demoted.",
		"Сначала назначьте другого администратора.", "Make another account an administrator first.")
	codeStaleVersion = define("stale_version", http.StatusConflict,
		"У права уже эта или более новая версия; ничего не изменено.", "The right already has this or a newer version; nothing changed.",
		"Отправьте событие с более новой версией.", "Send an event with a newer version.")
	codeUserMismatch = define("user_mismatch", http.StatusConflict,
		"Право принадлежит другому пользователю; ничего не изменено.", "The right belongs to another user; nothing changed.",
		"Проверьте user_handle права.", "Check the user_handle of the right.")
	codeRecoveryMode = define("recovery_mode", http.StatusConflict,
		"Панель в режиме восстановления после restore: она ничего не выдаёт нодам до сверки.",
		"The panel is in recovery mode after a restore: it hands nothing out to the nodes until the reconciliation.",
		"Завершите сверку по инструкции восстановления, затем повторите.", "Finish the reconciliation as the recovery runbook says, then try again.")
	codeCursorReset = define("cursor_reset", http.StatusGone,
		"Курсор от другого восстановления панели: номера изменений начались заново.",
		"The cursor belongs to another restore of the panel: the change numbers started again.",
		"Прочитайте права с начала, без after, и сверьте их со своими.",
		"Read the rights again from the start, without after, and compare them with yours.")
	codeNotInRecovery = define("not_in_recovery", http.StatusConflict,
		"Панель не в режиме восстановления: сверять нечего.", "The panel is not in recovery mode: there is nothing to reconcile.",
		"Ничего не делайте: права читаются и пишутся как обычно.", "Do nothing: rights are read and written as usual.")
	codeRestoreMismatch = define("restore_mismatch", http.StatusConflict,
		"restore_id не совпадает с текущим восстановлением панели.", "restore_id is not the panel's current restore.",
		"Узнайте текущий restore_id (GET /api/v1/reconciliation), прочитайте права с начала и сверьте их заново.",
		"Get the current restore_id (GET /api/v1/reconciliation), read the rights again from the start and reconcile them again.")
	codeReconcileTooEarly = define("reconciliation_too_early", http.StatusConflict,
		"Сверку можно завершить только после того, как администратор загрузит EpochAdvance.",
		"The reconciliation can be completed only after the administrator uploads the EpochAdvance.",
		"Продолжайте сверку и повторите позже: phase в GET /api/v1/reconciliation станет 2.",
		"Keep reconciling and try again later: phase in GET /api/v1/reconciliation becomes 2.")
	codeReconcileIncomplete = define("reconciliation_incomplete", http.StatusConflict,
		"Не все неотозванные права сверены в этом восстановлении.", "Not every right that is not revoked is reconciled in this restore.",
		"Для каждого права из rights пришлите новое состояние (PUT) или подтвердите его (POST /api/v1/reconciliation/confirm), затем повторите.",
		"For each right in rights send its new state (PUT) or confirm it (POST /api/v1/reconciliation/confirm), then try again.")
	codeAdvanceRefused = define("epoch_advance_refused", http.StatusConflict,
		"Панель не приняла EpochAdvance; эпоха и этап не изменились.",
		"The panel refused the EpochAdvance; the epoch and the phase did not change.",
		"Прочитайте причину в detail. Подпишите новую EpochAdvance программой mimas-recovery для этого восстановления, с эпохой выше наибольшей известной, и загрузите её.",
		"Read the reason in detail. Sign a new EpochAdvance with mimas-recovery for this restore, with an epoch above the highest known one, and upload it.")
	codeNoRecoveryKey = define("recovery_key_not_configured", http.StatusServiceUnavailable,
		"У панели не настроен публичный ключ восстановления.", "The panel has no recovery public key configured.",
		"Укажите recovery_public_key_file в настройках и перезапустите панель.",
		"Set recovery_public_key_file in the settings and restart the panel.")
	codeEpochNotAdvanced = define("epoch_not_advanced", http.StatusConflict,
		"Для этого действия панель должна принять EpochAdvance.",
		"The panel must accept the EpochAdvance before this action.",
		"Загрузите подписанную EpochAdvance (этап 2), дождитесь нод, которые ещё могут ответить, и повторите.",
		"Upload the signed EpochAdvance (phase 2), wait for the nodes that may still answer and try again.")
	codeRecoveryIncomplete = define("recovery_incomplete", http.StatusConflict,
		"Сверка нод или прав ещё не завершена.", "Node or rights reconciliation is incomplete.",
		"Проверьте evidence.checks в GET /api/v1/recovery-mode и завершите сверку.",
		"Check evidence.checks in GET /api/v1/recovery-mode and finish reconciliation.")
	codeUsernameTaken = define("username_taken", http.StatusConflict,
		"Учётная запись с таким именем уже есть.", "An account with this username already exists.",
		"Выберите другое имя.", "Choose another username.")
)

var (
	errBadJSON = errors.New("request body must be one JSON object with known fields")
	// Errors of the request checks of this package.
	errNeedsConfirmation = errors.New("the operation needs a fresh TOTP confirmation")
	errWrongHost         = errors.New("the request did not come to an admin address")
	errAddressNotAllowed = errors.New("the client address is not on integration.allowed_ips")
	errForwardedFor      = errors.New("a request from a trusted proxy needs a valid X-Forwarded-For")
	errBothCredentials   = errors.New("a session cookie and an Authorization header in one request")
	errNoWebSessions     = errors.New("browser sessions are not configured")
	errMethod            = errors.New("this endpoint does not accept the method")
)

// rateLimited: a request over a rate limit (ADR-0026 п. 12), with the time
// until the next one is allowed and what was counted.
type rateLimited struct {
	wait time.Duration
	what string
}

func (e rateLimited) Error() string { return "too many " + e.what + "; try again later" }

type correlationKey struct{}

func newCorrelationID() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

// withCorrelation gives the request its correlation_id once: AccessLog sets
// it first when it wraps the API, so the access log line and the reply carry
// the same value.
func withCorrelation(r *http.Request) (*http.Request, string) {
	if id, ok := r.Context().Value(correlationKey{}).(string); ok && id != "" {
		return r, id
	}
	id := newCorrelationID()
	return r.WithContext(context.WithValue(r.Context(), correlationKey{}, id)), id
}

// apiWriter carries the correlation_id of the request to fail.
type apiWriter struct {
	http.ResponseWriter
	correlation string
}

func (w *apiWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func correlationOf(w http.ResponseWriter) string {
	for {
		if aw, ok := w.(*apiWriter); ok {
			return aw.correlation
		}
		u, ok := w.(interface{ Unwrap() http.ResponseWriter })
		if !ok {
			return ""
		}
		w = u.Unwrap()
	}
}

// classify maps an error to its catalog entry and an English detail. The
// details are fixed texts of the packages (they may quote the caller's own
// input, never a secret); internal errors get no detail at all.
func classify(w http.ResponseWriter, err error) (*apiError, string) {
	var locked *auth.LockedError
	var limited rateLimited
	var tooLarge *http.MaxBytesError
	switch {
	case errors.As(err, &tooLarge):
		return codeTooLarge, "request body is too large"
	case errors.Is(err, entitlements.ErrCursorReset):
		return codeCursorReset, err.Error()
	case errors.Is(err, errBadJSON), errors.Is(err, page.ErrInvalid), errors.Is(err, auth.ErrInvalidPage), errors.Is(err, audit.ErrInvalid),
		errors.Is(err, accessstate.ErrInvalid), errors.Is(err, auth.ErrInvalidRequest), errors.Is(err, auth.ErrWeakPassword),
		errors.Is(err, auth.ErrInvalidUsername), errors.Is(err, entitlements.ErrInvalid), errors.Is(err, nodes.ErrInvalid),
		errors.Is(err, commands.ErrInvalid), errors.Is(err, alerts.ErrInvalid), errors.Is(err, recovery.ErrInvalid):
		return codeBadRequest, err.Error()
	case errors.Is(err, auth.ErrUnauthenticated):
		w.Header().Set("WWW-Authenticate", "Bearer")
		return codeUnauthenticated, err.Error()
	case errors.Is(err, auth.ErrInvalidCredentials), errors.Is(err, auth.ErrInvalidSetupToken), errors.Is(err, auth.ErrInvalidRecoveryToken):
		return codeInvalidCredentials, err.Error()
	case errors.As(err, &locked):
		w.Header().Set("Retry-After", strconv.Itoa(int(math.Ceil(locked.RetryAfter.Seconds()))))
		return codeLocked, "too many failed logins; try again later"
	case errors.Is(err, auth.ErrBusy):
		w.Header().Set("Retry-After", "1")
		return codeBusy, err.Error()
	case errors.Is(err, auth.ErrForbidden), errors.Is(err, commands.ErrNotAdmin):
		return codeForbidden, err.Error()
	case errors.Is(err, errNeedsConfirmation):
		return codeConfirmationRequired, err.Error()
	case errors.Is(err, auth.ErrSecondFactorRequired):
		return codeSecondFactorRequired, err.Error()
	case errors.Is(err, auth.ErrEnrollmentRequired):
		return codeEnrollmentRequired, err.Error()
	case errors.Is(err, auth.ErrInvalidCode):
		return codeInvalidCode, err.Error()
	case errors.Is(err, auth.ErrTOTPEnabled):
		return codeTOTPEnabled, err.Error()
	case errors.Is(err, auth.ErrNoEnrollment):
		return codeNoEnrollment, err.Error()
	case errors.Is(err, auth.ErrTOTPRequired):
		return codeTOTPRequired, err.Error()
	case errors.Is(err, auth.ErrCSRF):
		return codeCSRF, err.Error()
	case errors.Is(err, errWrongHost):
		return codeHostNotAllowed, err.Error()
	case errors.Is(err, errAddressNotAllowed):
		return codeAddressNotAllowed, err.Error()
	case errors.Is(err, errForwardedFor):
		return codeForwardedFor, err.Error()
	case errors.As(err, &limited):
		w.Header().Set("Retry-After", strconv.Itoa(max(1, int(math.Ceil(limited.wait.Seconds())))))
		return codeRateLimited, limited.Error()
	case errors.Is(err, errBothCredentials):
		return codeAmbiguous, err.Error()
	case errors.Is(err, errNoWebSessions):
		return codeWebDisabled, err.Error()
	case errors.Is(err, errMethod):
		return codeMethodNotAllowed, err.Error()
	case errors.Is(err, auth.ErrLastAdministrator):
		return codeLastAdministrator, err.Error()
	case errors.Is(err, auth.ErrUsernameTaken):
		return codeUsernameTaken, err.Error()
	case errors.Is(err, auth.ErrNotFound), errors.Is(err, entitlements.ErrNotFound), errors.Is(err, nodes.ErrNotFound),
		errors.Is(err, accessstate.ErrNotFound), errors.Is(err, alerts.ErrNotFound), errors.Is(err, recovery.ErrNoNode):
		return codeNotFound, err.Error()
	case errors.Is(err, alerts.ErrChanged):
		return codeAlertChanged, err.Error()
	case errors.Is(err, commands.ErrNotFound), errors.Is(err, commands.ErrForbidden):
		// Another node's command is not found under this node.
		return codeNotFound, commands.ErrNotFound.Error()
	case errors.Is(err, entitlements.ErrEventReused):
		return codeEventReused, err.Error()
	case errors.Is(err, nodes.ErrExists):
		return codeExists, err.Error()
	case errors.Is(err, commands.ErrUnsupported):
		return codeUnsupported, err.Error()
	case errors.Is(err, commands.ErrBacklog):
		// The node's queue is full: retry after it delivers and finishes.
		w.Header().Set("Retry-After", "30")
		return codeQueueFull, err.Error()
	case errors.Is(err, commands.ErrConflict):
		return codeConflict, err.Error()
	case errors.Is(err, entitlements.ErrRightChanged):
		return codeConflict, err.Error()
	case errors.Is(err, entitlements.ErrNotInRecovery), errors.Is(err, recovery.ErrNotActive):
		return codeNotInRecovery, err.Error()
	case errors.Is(err, recovery.ErrTooEarly):
		return codeEpochNotAdvanced, err.Error()
	case errors.Is(err, recovery.ErrIncomplete):
		return codeRecoveryIncomplete, err.Error()
	case errors.Is(err, entitlements.ErrRestoreMismatch), errors.Is(err, recovery.ErrMismatch):
		return codeRestoreMismatch, err.Error()
	case errors.Is(err, entitlements.ErrTooEarly):
		return codeReconcileTooEarly, err.Error()
	case errors.Is(err, recovery.ErrAdvanceRefused):
		return codeAdvanceRefused, err.Error()
	case errors.Is(err, errNoRecoveryKey):
		return codeNoRecoveryKey, err.Error()
	case errors.Is(err, recovery.ErrActive):
		return codeRecoveryMode, err.Error()
	case errors.Is(err, errControlOff):
		return codeControlOff, err.Error()
	case errors.Is(err, auth.ErrAlreadySetUp):
		return codeAlreadySetUp, err.Error()
	}
	return codeInternal, "internal error"
}

// fail writes the catalog reply for err. Internal errors are logged by
// operation, SQLSTATE and correlation_id only, without details.
func (h *handler) fail(w http.ResponseWriter, operation string, err error) {
	e, detail := classify(w, err)
	if e == codeRateLimited {
		omitRateLimitAccessLog(w)
	}
	id := correlationOf(w)
	if e == codeInternal {
		var pg *pgconn.PgError
		sqlstate := ""
		if errors.As(err, &pg) {
			sqlstate = pg.Code
		}
		h.logger.Error("request failed", "operation", operation, "sqlstate", sqlstate, "correlation_id", id)
	}
	reply(w, e.Status, catalogued(w, map[string]any{}, e, detail))
}

// catalogued adds the catalog fields of e to an error reply body: the code,
// the detail, both texts, the next action and the correlation_id.
func catalogued(w http.ResponseWriter, body map[string]any, e *apiError, detail string) map[string]any {
	body["error"], body["message"] = e.Code, detail
	body["text"] = map[string]string{"ru": e.RU, "en": e.EN}
	body["next"] = map[string]string{"ru": e.NextRU, "en": e.NextEN}
	body["correlation_id"] = correlationOf(w)
	return body
}

/**
 * DBMCI CRM helper — paste this into a new Google Apps Script project (script.google.com).
 * It lets the CRM create Google Calendar events (with pop-up reminders) and send emails
 * from YOUR Google account, without any passwords stored in the CRM.
 *
 * Setup (once):
 *  1. Project Settings (gear icon) -> Script properties -> Add property:  SECRET = <any long random text>
 *  2. Deploy -> New deployment -> type "Web app" -> Execute as: Me -> Who has access: Anyone -> Deploy
 *  3. Authorise when Google asks, then copy the Web app URL.
 *  4. In Render (dbmci-crm-env): GOOGLE_SCRIPT_URL = that URL, GOOGLE_SCRIPT_SECRET = the same SECRET.
 */
function doPost(e) {
  try {
    var p = JSON.parse(e.postData.contents);
    var secret = PropertiesService.getScriptProperties().getProperty('SECRET');
    if (!secret || p.secret !== secret) return out({ ok: false, error: 'wrong secret' });

    if (p.action === 'ping') {
      return out({ ok: true, account: Session.getEffectiveUser().getEmail() });
    }
    if (p.action === 'create_event') {
      var opts = { description: p.description || '' };
      var me = Session.getEffectiveUser().getEmail().toLowerCase();
      if (p.guest && p.guest.toLowerCase() !== me) { opts.guests = p.guest; opts.sendInvites = true; }
      var ev = CalendarApp.getDefaultCalendar().createEvent(p.title, new Date(p.start), new Date(p.end), opts);
      ev.removeAllReminders();
      ev.addPopupReminder(10);
      ev.addPopupReminder(0);
      return out({ ok: true, id: ev.getId() });
    }
    if (p.action === 'update_event') {
      var ev2 = CalendarApp.getEventById(p.id);
      if (!ev2) return out({ ok: false, error: 'event not found' });
      ev2.setTime(new Date(p.start), new Date(p.end));
      if (p.title) ev2.setTitle(p.title);
      if (p.description) ev2.setDescription(p.description);
      return out({ ok: true, id: ev2.getId() });
    }
    if (p.action === 'delete_event') {
      var ev3 = CalendarApp.getEventById(p.id);
      if (ev3) ev3.deleteEvent();
      return out({ ok: true });
    }
    if (p.action === 'send_mail') {
      MailApp.sendEmail({ to: p.to, subject: p.subject, body: p.body, name: p.from_name || 'DBMCI CRM' });
      return out({ ok: true });
    }
    return out({ ok: false, error: 'unknown action ' + p.action });
  } catch (err) {
    return out({ ok: false, error: String(err) });
  }
}

function out(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

/** Run this once from the editor (select it, click Run) to grant Calendar + Gmail access. */
function authorise() {
  CalendarApp.getDefaultCalendar();
  MailApp.getRemainingDailyQuota();
}

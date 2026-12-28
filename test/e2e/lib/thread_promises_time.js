'use strict';

// Independent display oracle for the synthetic ISO check-in and the viewing device's zone.
function expectedTime({ when, created_at }, timeZone) {
  if (!when) return null;
  const date = new Date(when);
  const fmt = options => new Intl.DateTimeFormat('en-US', { timeZone, ...options });
  const clock = fmt({ hour:'numeric', minute:'2-digit', hour12:true, timeZoneName:'short' });
  const day = fmt({ year:'numeric', month:'short', day:'numeric' });
  const prefix = day.format(date) === day.format(new Date(created_at)) ? ''
    : fmt({ month:'short', day:'numeric' }).format(date) + ', ';
  return prefix + clock.format(date).replace(/\s+/g, ' ');
}

module.exports = { expectedTime };

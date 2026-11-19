# SPDX-License-Identifier: MIT
"""Integer-only Hammer-Time simulation. Mirrored by static/arcade/hammer.js."""
RULES_VERSION = 2


def create_hammer(s):
    s.update(x=10000, y=55000, vy=0, facing=1, grounded=True, lives=3,
             camera=0, chunk=0, platforms=[], opponents=[], effects=[], hazards=[],
             crates=[], pickups=[], swing=0, next_swing=0, invulnerable_until=0,
             last_input=0, hits=0, jumps=0, dash_until=0, dash_ready=0,
             combo=0, combo_until=0, best_combo=0, deflections=0,
             shield_until=0, fury_until=0, hurt_at=-100, notice='', notice_until=0)


def notice(s, text):
    s.update(notice=text, notice_until=s['frame']+45)


def damage(s):
    frame = s['frame']
    if frame < s['invulnerable_until'] or frame < s['dash_until']:
        return
    if frame < s['shield_until']:
        s['shield_until'] = 0
        s['invulnerable_until'] = frame+24
        notice(s, 'SHIELD BLOCK')
        return
    s['lives'] -= 1
    s.update(invulnerable_until=frame+48, hurt_at=frame, combo=0)
    notice(s, 'OUCH!')


def defeat(s, e, reflected=False):
    frame = s['frame']
    s['combo'] = s['combo']+1 if frame <= s['combo_until'] else 1
    s['combo_until'] = frame+100
    s['best_combo'] = max(s['best_combo'], s['combo'])
    points = (10+e['kind']*5)*(min(4, 1+(s['combo']-1)//3))+(5 if reflected else 0)
    s['score'] += points
    s['hits'] += 1
    s['effects'].append(dict(x=e['x'], y=e['y'], kind=e['kind'], at=frame,
                             direction=s['facing'], points=points))


def strike_opponent(s, e, reflected=False):
    if s['frame'] < e.get('stunned_until', 0):
        return False
    e['hp'] -= 1
    e['stunned_until'] = s['frame']+12
    if e['hp'] <= 0:
        defeat(s, e, reflected)
        return True
    notice(s, 'ARMOUR CRACKED')
    return False


def spawn_chunk(s, random_number):
    frame, chunk = s['frame'], s['chunk']
    start = chunk*72000
    height = 45000-(random_number(s)%2)*1000
    platforms = [dict(x=start+24000, y=height, w=15000)]
    if chunk%2:
        platforms.append(dict(x=start+44000, y=height-10000, w=15000))
    s['platforms'].extend(platforms)
    locations = [(31000, height), (62000, 55000)]
    if chunk%2:
        locations.append((50000, height-10000))
    for offset, y in locations:
        kind = random_number(s)%3
        s['opponents'].append(dict(x=start+offset, y=y, kind=kind,
            left=start+offset-5500, right=start+offset+5500, hp=2 if kind==2 else 1,
            next_attack=frame+40+random_number(s)%45, windup=0, aim=1,
            stunned_until=0, serial=chunk*3+len(s['opponents'])))
    s['crates'].append(dict(x=start+18000, y=55000))
    pickup_kind = chunk%3  # shield, fury, health; all are reachable with a jump.
    s['pickups'].append(dict(x=start+37000, y=height-3600, kind=pickup_kind))
    s['chunk'] += 1


def spray(s, e):
    # Bursts start at the clothed character's pelvis, with a finite reach/lifetime.
    frame, kind, direction = s['frame'], e['kind'], e['aim']
    target_dy = (s['y']-e['y'])//12
    target_dy = max(-500, min(500, target_dy))
    spreads = [(-3,-2,-1,0,1,2,3), (-2,-1,0,1,2), (-4,-3,-2,-1,0,1,2,3,4)][kind]
    for i, spread in enumerate(spreads):
        s['hazards'].append(dict(x=e['x']+direction*1000, y=e['y']-4200,
            vx=direction*(720+kind*70), vy=target_dy+spread*(90 if kind==1 else 125),
            at=frame, ttl=23, kind=(i+kind)%2, friendly=False))
    e['next_attack'] = frame+max(36, 88-kind*8-frame//180)


def step_hammer(s, controls, random_number):
    frame = s['frame']
    if frame > s['combo_until']:
        s['combo'] = 0
    move = int(bool(controls&2))-int(bool(controls&1))
    if move:
        s['facing'] = move
    if controls&16 and not s['last_input']&16 and frame >= s['dash_ready']:
        s.update(dash_until=frame+7, dash_ready=frame+50)
    dx = s['facing']*920 if frame < s['dash_until'] else move*340
    s['x'] = max(s['camera']+1800, s['x']+dx)
    if controls&4 and not s['last_input']&4 and (s['grounded'] or s['jumps']<2):
        s['vy'] = -1450 if s['grounded'] else -1250
        s['jumps'] += 1
        s['grounded'] = False
    previous_y = s['y']
    s['vy'] += 80
    s['y'] += s['vy']
    s['grounded'] = False
    floors = [55000]+[p['y'] for p in s['platforms']
        if p['x']-1200 <= s['x'] <= p['x']+p['w']+1200]
    if s['vy'] >= 0:
        landings = [y for y in floors if previous_y <= y <= s['y']]
        if landings:
            s.update(y=min(landings), vy=0, grounded=True, jumps=0)
    s['camera'] = max(s['camera'], s['x']-15000)
    while s['chunk']*72000 < s['camera']+100000:
        spawn_chunk(s, random_number)
    s['swing'] = max(0, s['swing']-1)
    fury = frame < s['fury_until']
    if controls&8 and frame >= s['next_swing']:
        s.update(swing=12, next_swing=frame+(12 if fury else 23))
    active_swing = 3 <= s['swing'] <= 10
    reach = 11000 if fury else 8500
    for e in s['opponents']:
        if e['hp'] <= 0:
            continue
        direction = -1 if e['x'] > s['x'] else 1
        speed = (45,100,55)[e['kind']]
        if frame >= e['stunned_until'] and not e['windup']:
            e['x'] = max(e['left'], min(e['right'], e['x']+direction*speed))
        distance = (e['x']-s['x'])*s['facing']
        if active_swing and -1200 <= distance <= reach and abs(e['y']-s['y']) <= 6500:
            strike_opponent(s, e)
        if e['hp'] <= 0:
            continue
        if frame < e['stunned_until']:
            e['windup'] = 0
            continue
        if abs(e['x']-s['x']) < 2700 and abs(e['y']-s['y']) < 6000:
            damage(s)
        if e['windup']:
            e['windup'] -= 1
            if not e['windup']:
                spray(s, e)
        elif frame >= e['next_attack'] and abs(e['x']-s['x']) < 26000 and abs(e['y']-s['y']) < 15000:
            e['windup'] = (18,12,24)[e['kind']]
            e['aim'] = direction
    hazards = []
    for h in s['hazards']:
        if frame-h['at'] >= h['ttl']:
            continue
        h['x'] += h['vx']
        h['y'] += h['vy']
        distance = (h['x']-s['x'])*s['facing']
        if not h['friendly'] and active_swing and 1200 <= distance <= reach and s['y']-9500 <= h['y'] <= s['y']-600:
            h.update(friendly=True, vx=s['facing']*1050, vy=-h['vy'])
            s['deflections'] += 1
            notice(s, 'RETURN TO SENDER')
        if h['friendly']:
            struck = False
            for e in s['opponents']:
                if e['hp']>0 and abs(e['x']-h['x'])<2100 and e['y']-9000 <= h['y'] <= e['y']:
                    strike_opponent(s, e, True)
                    struck = True
                    break
            if struck:
                continue
        elif abs(h['x']-s['x']) < 2100 and s['y']-8500 <= h['y'] <= s['y']-400:
            damage(s)
            continue
        hazards.append(h)
    s['hazards'] = hazards[-160:]
    crates = []
    for crate in s['crates']:
        distance = (crate['x']-s['x'])*s['facing']
        if active_swing and -1200 <= distance <= reach and abs(crate['y']-s['y'])<6500:
            s['score'] += 5
            s['effects'].append(dict(x=crate['x'], y=crate['y'], kind=-1,
                                     at=frame, direction=s['facing'], points=5))
            notice(s, 'CRATE BONUS +5')
        elif crate['x'] > s['camera']-6000:
            crates.append(crate)
    s['crates'] = crates
    pickups = []
    for p in s['pickups']:
        if abs(p['x']-s['x'])<2600 and abs(p['y']-(s['y']-4500))<5000:
            if p['kind']==0:
                s['shield_until'] = frame+210
                notice(s, 'SHIELD: 7 SECONDS')
            elif p['kind']==1:
                s['fury_until'] = frame+210
                notice(s, 'RAPID MALLET: 7 SECONDS')
            else:
                s['lives'] = min(3, s['lives']+1)
                notice(s, 'HEALTH RESTORED')
            s['score'] += 5
        elif p['x'] > s['camera']-6000:
            pickups.append(p)
    s['pickups'] = pickups
    s['opponents'] = [e for e in s['opponents'] if e['hp']>0 and e['x']>s['camera']-6000]
    s['platforms'] = [p for p in s['platforms'] if p['x']+p['w']>s['camera']-6000]
    s['effects'] = [e for e in s['effects'] if frame-e['at']<24]
    s['last_input'] = controls
    if s['lives'] <= 0:
        s.update(ended=True, reason='hammer-hit')
    elif frame+1 >= 90*30:
        s.update(ended=True, reason='hammer-time')

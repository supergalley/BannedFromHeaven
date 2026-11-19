"""Hammer-Time hazards, counterplay, physics and cross-language replay integrity."""
import json
import os
import unittest
from pathlib import Path

if not os.environ.get('jokeDB', '').startswith('/tmp/'):
    raise RuntimeError('Set jokeDB to a disposable /tmp/ database')
from app.arcade.rules import create_game, step_game, replay_score, validate_trace, ReplayError, game_rules_version
from app.arcade.hammer import spray, damage


class HammerTimeTest(unittest.TestCase):
    def isolated(self):
        s=create_game('hammer-time',1);step_game(s,0)
        s.update(opponents=[],hazards=[],crates=[],pickups=[],chunk=100)
        return s

    def enemy(self,s,**changes):
        e=dict(x=s['x']+18000,y=s['y'],kind=0,left=s['x']+18000,right=s['x']+18000,
               hp=1,next_attack=0,windup=0,aim=-1,stunned_until=0,serial=1)
        e.update(changes);return e

    def hazard(self,s,**changes):
        h=dict(x=s['x'],y=s['y']-4200,vx=0,vy=0,at=s['frame'],ttl=23,kind=0,friendly=False)
        h.update(changes);return h

    def test_jump_double_jump_and_landing(self):
        s=self.isolated();step_game(s,4);self.assertEqual(s['jumps'],1)
        step_game(s,0);step_game(s,4);self.assertEqual(s['jumps'],2)
        step_game(s,0);velocity=s['vy'];step_game(s,4)
        self.assertEqual(s['vy'],velocity+80)  # no third jump
        for _ in range(70):step_game(s,0)
        self.assertTrue(s['grounded']);self.assertEqual(s['jumps'],0)
        s['x']=31000;step_game(s,4)
        for _ in range(40):step_game(s,0)
        self.assertIn(s['y'],[p['y'] for p in s['platforms']])

    def test_windup_then_many_short_range_projectiles(self):
        s=self.isolated();e=self.enemy(s);s['opponents']=[e]
        step_game(s,0);self.assertEqual(e['windup'],18);self.assertEqual(s['hazards'],[])
        for _ in range(18):step_game(s,0)
        self.assertEqual(len(s['hazards']),7)
        self.assertTrue(all(h['vx']<0 for h in s['hazards']))
        self.assertEqual({h['kind'] for h in s['hazards']},{0,1})
        s['opponents']=[];s['x']=50000
        for _ in range(24):step_game(s,0)
        self.assertEqual(s['hazards'],[])

    def test_projectile_origin_and_patterns_differ(self):
        s=self.isolated();counts=[]
        for kind in range(3):
            e=self.enemy(s,kind=kind);s['hazards']=[];spray(s,e)
            counts.append(len(s['hazards']))
            self.assertTrue(all(h['y']==e['y']-4200 for h in s['hazards']))
            self.assertTrue(all(h['ttl']==23 for h in s['hazards']))
        self.assertEqual(counts,[7,5,9])

    def test_hazards_damage_once_during_grace_period(self):
        s=self.isolated();s['hazards']=[self.hazard(s),self.hazard(s,kind=1)]
        step_game(s,0);self.assertEqual(s['lives'],2)
        s['hazards']=[self.hazard(s)];step_game(s,0);self.assertEqual(s['lives'],2)
        self.assertEqual(s['combo'],0)

    def test_deflect_and_return_to_sender_bonus(self):
        s=self.isolated();s['swing']=10;s['next_swing']=100
        s['hazards']=[self.hazard(s,x=s['x']+5000,vx=-700)]
        s['opponents']=[self.enemy(s,x=s['x']+10000,left=s['x']+10000,right=s['x']+10000,next_attack=1000)]
        step_game(s,0);self.assertTrue(s['hazards'][0]['friendly']);self.assertEqual(s['deflections'],1)
        self.assertGreater(s['hazards'][0]['vx'],0)
        for _ in range(10):step_game(s,0)
        self.assertEqual(s['hits'],1);self.assertEqual(s['score'],15)

    def test_dash_evades_damage_and_has_cooldown(self):
        s=self.isolated();x=s['x'];step_game(s,16)
        self.assertEqual(s['x']-x,920)
        damage(s);self.assertEqual(s['lives'],3)
        ready=s['dash_ready'];step_game(s,0);step_game(s,16)
        self.assertEqual(s['dash_ready'],ready)
        for _ in range(50):step_game(s,0)
        damage(s);self.assertEqual(s['lives'],2)
        step_game(s,16);self.assertGreater(s['dash_ready'],ready)

    def test_armour_needs_separate_hits_and_combos_reward_chain(self):
        s=self.isolated();s['opponents']=[self.enemy(s,x=s['x']+5000,left=0,right=50000,kind=2,hp=2,next_attack=9999)]
        for _ in range(8):step_game(s,8)
        self.assertEqual(s['hits'],0);self.assertEqual(s['opponents'][0]['hp'],1)
        for _ in range(25):step_game(s,8)
        self.assertEqual(s['hits'],1);self.assertEqual(s['score'],20)
        s['opponents']=[]
        from app.arcade.hammer import defeat
        for _ in range(3):defeat(s,self.enemy(s))
        self.assertEqual(s['combo'],4);self.assertEqual(s['score'],60)
        damage(s);self.assertEqual(s['combo'],0)

    def test_crates_and_each_pickup_once(self):
        s=self.isolated();s['crates']=[dict(x=s['x']+5000,y=s['y'])]
        for _ in range(10):step_game(s,8)
        self.assertEqual(s['score'],5);self.assertEqual(s['crates'],[])
        for kind in range(3):
            s['pickups']=[dict(x=s['x'],y=s['y']-4500,kind=kind)]
            if kind==2:s['lives']=2
            step_game(s,0);self.assertEqual(s['pickups'],[])
        self.assertEqual(s['lives'],3);self.assertEqual(s['score'],20)
        self.assertGreater(s['shield_until'],s['frame']);self.assertGreater(s['fury_until'],s['frame'])
        damage(s);self.assertEqual(s['lives'],3);self.assertEqual(s['shield_until'],0)

    def test_rapid_mallet_cooldown_and_hazard_memory_bound(self):
        s=self.isolated();s['fury_until']=100;frame=s['frame'];step_game(s,8)
        self.assertEqual(s['next_swing'],frame+12)
        s['hazards']=[self.hazard(s,x=s['x']+40000) for _ in range(300)]
        step_game(s,0);self.assertLessEqual(len(s['hazards']),160)
        for _ in range(24):step_game(s,0)
        self.assertEqual(s['hazards'],[])

    def test_time_limit_and_version(self):
        s=self.isolated()
        while not s['ended']:step_game(s,0)
        self.assertEqual(s['frame'],2700);self.assertEqual(s['reason'],'hammer-time')
        self.assertEqual(game_rules_version('hammer-time'),2)
        self.assertEqual(game_rules_version('hell-serpent'),1)
        with self.assertRaises(ReplayError):validate_trace('hammer-time',5,[[0,32]])
        with self.assertRaises(ReplayError):replay_score('hammer-time',1,20,[])

    def test_complete_states_match_javascript_snapshots(self):
        fixtures=json.loads((Path(__file__).parent/'fixtures'/'hammer_snapshots.json').read_text())
        by_seed={}
        for fixture in fixtures:by_seed.setdefault(fixture['seed'],{})[fixture['frame']]=fixture['state']
        for seed,expected in by_seed.items():
            s=create_game('hammer-time',seed)
            while not s['ended'] and s['frame']<max(expected):
                frame=s['frame'];controls=(10 if frame%240<170 else 8)|(16 if frame%110==0 else 0)|(4 if frame%150 in (40,51) else 0)
                step_game(s,controls)
                if s['frame'] in expected:self.assertEqual(s,expected[s['frame']],(seed,s['frame']))

#!/usr/bin/env python3
"""Safe routing bridge. Runs on the Polly host. Does not replace BirdPi's existing song playback.

'roast' selects and optionally performs Polly only: audio on Polly's own LMS player
(or local ALSA fallback) with beak GPIO on this host.
'say' has Polly speak a fixed system line (e.g. update status). It never stops or starts
another player: it waits for other songs to end, refuses if Polly's player is synced to
anything, and records nothing. Exit 3 means nothing was played.
In 4-bird mode the LMS performance gate keeps Polly and José's songs exclusive.
'song-route' returns a routing plan only; this adapter does NOT start songs.
"""
import argparse
import contextlib
import json
import fcntl
import time
from pathlib import Path
from birdpi_roles import route, validate_comedy, RoutingError
from lms_gate import build_gate, make_client, GateUnavailable
from polly_performer import PollyPerformer, AplaySink, LmsSink, Light, CameraPause
import chirp_engine

BASE_DIR = Path(__file__).resolve().parent


def default_config_path():
    """Per-device config written by pi5_setup.sh wins over the repo default."""
    local=BASE_DIR/'config'/'birdpi_topology.local.json'
    return local if local.exists() else BASE_DIR/'config'/'birdpi_topology.json'


def load_config(path):
    data=json.loads(Path(path).read_text())
    if type(data.get('bird_count')) is not int:
        raise RoutingError('bird_count must be exactly 1, 4, or 5')
    route(data['bird_count'],'polly','comedy')
    return data


def load_pins(cfg):
    pins_file=cfg.get('polly_pins_file')
    if not pins_file:
        return {}
    pins=json.loads((BASE_DIR/pins_file).read_text())
    return {k:pins[k] for k in ('beak','body','lights','light') if k in pins}


def audio_output(cfg):
    output=cfg.get('audio',{}).get('output','lms')
    if output not in ('lms','aplay'):
        raise ValueError('audio.output must be "lms" or "aplay"')
    return output


def build_sink(cfg):
    """Return (sink, polly_player_id or None)."""
    if audio_output(cfg)=='aplay':
        return AplaySink(device=cfg.get('audio',{}).get('aplay_device')),None
    lms_cfg=cfg.get('lms',{})
    client=make_client(lms_cfg)
    name=lms_cfg.get('polly_player','birdpi-polly')
    player=client.find_player(name)
    if not player or str(player.get('connected',0))!='1':
        raise GateUnavailable(f'Polly LMS player {name!r} is not registered/connected on {client.host}')
    audio=cfg.get('audio',{})
    sink=LmsSink(client,player['playerid'],client.local_ip(),
                 port=int(audio.get('serve_port',0)),
                 start_timeout_s=float(audio.get('lms_start_timeout_s',8.0)))
    return sink,player['playerid']


def build_light(cfg):
    return Light(load_pins(cfg),active_high=cfg.get('light',{}).get('active_high',True) is not False)


def build_camera(cfg):
    vision=cfg.get('vision',{})
    return CameraPause(vision.get('url','http://127.0.0.1:8090')) if vision.get('enabled') is True else None


def build_performer(cfg, sink, light=None):
    beak=cfg.get('beak',{})
    pins=load_pins(cfg)
    return PollyPerformer(pins,sink,
                          audio_latency_s=float(beak.get('audio_latency_s',0.0)),
                          pulse_s=float(beak.get('pulse_s',0.05)),
                          pulse_interval_s=float(beak.get('pulse_interval_s',0.3)),
                          min_gap_s=float(beak.get('min_gap_s',0.15)),
                          light=light if light is not None else build_light(cfg),
                          move_while_talking=cfg.get('body',{}).get('move_while_talking',True) is not False,
                          camera=build_camera(cfg))


@contextlib.contextmanager
def _performance_lock():
    # Serializes Polly performances from separate processes on this host.
    lock_path=Path('data/birdpi-main-performance.lock')
    lock_path.parent.mkdir(parents=True,exist_ok=True)
    with lock_path.open('a+') as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
        yield


def _perform_exclusive(gate, performer, wav, ranges, duration, max_wait_s):
    """Returns the performer result, or None if a song kept the gate."""
    with _performance_lock():
        if not gate.acquire(max_wait_s):
            return None
        try:
            return performer.perform(wav,ranges,duration)
        finally:
            gate.release()


def addressed(name, text):
    """'Jon, nice shirt...' when Polly knows who she is roasting."""
    if not name:
        return text
    if text[:1].isupper() and text[1:2].islower():
        text = text[0].lower() + text[1:]
    return f'{name}, {text}'


def roast(count, db_path, tags, listeners, session, tts_url, play=False, gate=None, performer=None,
          max_wait_s=0.0, address=None):
    target=route(count,'polly','comedy')
    tagset={s.strip() for s in tags.split(',') if s.strip()}
    # Note: adult_mode and a challenge are OPERATOR-provided, not auto-enabled here.
    if 'adult_mode' not in tagset or not tagset.intersection({'direct_insult','roast_request','roast_challenge'}):
        raise RoutingError('Roasts require explicit adult_mode and a human challenge/request tag')
    db=chirp_engine.connect(db_path)
    ch=chirp_engine.select(db, 'polly',tagset, listeners, session)
    if ch is None:
        return {'selected': None, 'route':vars(target),'recorded':False}
    validate_comedy(ch,count)
    if not play:
        return {'selected':ch,'route':vars(target),'audio_cues':None,'recorded':False,'played':False}
    return _perform_chirp(db,ch,target,session,listeners,tts_url,gate,performer,max_wait_s,address)


def greet(count, db_path, person_id, name, session, tts_url, gate, performer, max_wait_s=0.0):
    """Polly greets someone the camera just saw, by name. The caller decides whether it's been long enough."""
    target=route(count,'polly','comedy')
    db=chirp_engine.connect(db_path)
    tags={'adult_mode','arrival'}
    # A line this person hasn't heard first; then any line, because a repeat beats silence.
    ch=(chirp_engine.select(db,'polly',tags,[person_id],session,types={'greeting'})
        or chirp_engine.select(db,'polly',tags,[],None,cooldown_hours=0,types={'greeting'}))
    if ch is None:
        return {'selected':None,'route':vars(target),'recorded':False,'played':False,'reason':'no_greeting'}
    validate_comedy(ch,count)
    return _perform_chirp(db,ch,target,session,[person_id],tts_url,gate,performer,max_wait_s,name)


def _perform_chirp(db, ch, target, session, listeners, tts_url, gate, performer, max_wait_s, address):
    # Synthesize before taking the gate so a slow Piper call never holds the shared bird.
    spoken=addressed(address,ch['text'])
    wav,meta,key=chirp_engine.render(db,'polly',spoken,tts_url,ch['id'])
    cues={'duration':meta.get('duration'),'singing_ranges':meta.get('singing_ranges',[]),
          'voice_model':meta.get('voice_model'),'speaker_id':meta.get('speaker_id'),'cache_key':key}
    result={'selected':ch,'route':vars(target),'audio_cues':cues,'recorded':False,'played':False,
            'gate':gate.kind,'addressed':address,'spoken':spoken}
    perf=_perform_exclusive(gate,performer,wav,cues['singing_ranges'],cues['duration'],max_wait_s)
    if perf is None:
        result['reason']='song_playing'
        return result
    result['motor_output']=perf['beak']
    result['played']=perf['played']
    if perf.get('error'):
        result['error']=perf['error']
    if perf['played']:
        chirp_engine.record(db,ch,session,listeners)
        result['recorded']=True
    return result


def play_roast(cfg, db_path, tags, listeners, session, tts_url, address=None, light=None):
    count=cfg['bird_count']
    sink,polly_id=build_sink(cfg)
    gate=build_gate(count,cfg.get('lms'),exclude_ids=[polly_id] if polly_id else [])
    performer=build_performer(cfg,sink,light)
    return roast(count,db_path,tags,listeners,session,tts_url,True,gate,performer,
                 float(cfg.get('queue',{}).get('polly_max_wait_s',300)),address)


def play_greet(cfg, db_path, person_id, name, session, tts_url, max_wait_s, light=None):
    count=cfg['bird_count']
    sink,polly_id=build_sink(cfg)
    gate=build_gate(count,cfg.get('lms'),exclude_ids=[polly_id] if polly_id else [])
    return greet(count,db_path,person_id,name,session,tts_url,gate,build_performer(cfg,sink,light),max_wait_s)


def say(text, db_path, tts_url, performer, others_playing=lambda: [], max_wait_s=0.0,
        sleep=time.sleep, clock=time.monotonic):
    """Polly speaks a system line. Only observes other players: waits, never stops them."""
    db=chirp_engine.connect(db_path)
    wav,meta,_=chirp_engine.render(db,'polly',text,tts_url)
    with _performance_lock():
        deadline=clock()+max_wait_s
        while others_playing():
            if clock()>=deadline:
                return {'text':text,'played':False,'reason':'song_playing'}
            sleep(1.0)
        perf=performer.perform(wav,meta.get('singing_ranges',[]),meta.get('duration'))
    result={'text':text,'played':perf['played'],'motor_output':perf['beak']}
    if perf.get('error'):
        result['error']=perf['error']
    return result


def play_say(cfg, db_path, text, tts_url, max_wait_s, light=None):
    sink,polly_id=build_sink(cfg)
    others_playing=lambda: []
    if polly_id:
        client=make_client(cfg.get('lms',{}))

        def refuse_if_synced():
            partners=client.sync_partners(polly_id)
            if partners:
                raise GateUnavailable(f'Polly player is synced with {partners}; refusing to speak')
        refuse_if_synced()
        # Synthesis and waiting take time; check again at the moment LMS is told to play.
        sink.before_play=refuse_if_synced
        others_playing=lambda: [p for p in client.playing_players() if p!=polly_id]
    return say(text,db_path,tts_url,build_performer(cfg,sink,light),others_playing,max_wait_s)


def main(argv=None):
    p=argparse.ArgumentParser(description='BirdPi v10 role/topology bridge')
    p.add_argument('--config',default=str(default_config_path()))
    p.add_argument('--db',default='data/chirps.sqlite')
    sub=p.add_subparsers(dest='action',required=True)
    sub.add_parser('status')
    sub.add_parser('song-route')
    a=sub.add_parser('roast');a.add_argument('--tags',required=True);a.add_argument('--listeners',default='');a.add_argument('--session',default='demo');a.add_argument('--play',action='store_true');a.add_argument('--tts-url',default='http://127.0.0.1:8081');a.add_argument('--address',help='Name Polly says first, e.g. Jon')
    s=sub.add_parser('say');s.add_argument('--text',required=True);s.add_argument('--tts-url',default='http://127.0.0.1:8081');s.add_argument('--max-wait',type=float,default=30.0)
    args=p.parse_args(argv)
    try:
        cfg=load_config(args.config)
        count=cfg['bird_count']
        if args.action=='status':
            result={'bird_count':count,'mode':route(count,'polly','comedy').mode,'comedy':vars(route(count,'polly','comedy')),
                    'singing':vars(route(count,'jose','sing')) if count>1 else None,
                    'gate':build_gate(count,cfg.get('lms')).kind,
                    'audio_output':audio_output(cfg),
                    'polly_player':cfg.get('lms',{}).get('polly_player','birdpi-polly'),
                    'polly_pins':load_pins(cfg),
                    'note':'Only Polly does comedy, only José sings'}
        elif args.action=='song-route':
            result={'route':vars(route(count,'jose','sing')),'dispatched':False,
                    'note':'Pass this route to the existing BirdPi song scheduler; bridge does not invoke it'}
        elif args.action=='say':
            Path(args.db).parent.mkdir(parents=True,exist_ok=True)
            result=play_say(cfg,args.db,args.text,args.tts_url,args.max_wait)
        else:
            Path(args.db).parent.mkdir(parents=True,exist_ok=True)
            listeners=[s.strip() for s in args.listeners.split(',') if s.strip()]
            if args.play:
                result=play_roast(cfg,args.db,args.tags,listeners,args.session,args.tts_url,args.address)
            else:
                result=roast(count,args.db,args.tags,listeners,args.session,args.tts_url)
        print(json.dumps(result,ensure_ascii=False,indent=2))
    except (RoutingError,GateUnavailable,ValueError,OSError) as exc:
        p.exit(2,'Error: '+str(exc)+'\n')
    if args.action=='say' and not result.get('played'):
        p.exit(3)

if __name__=='__main__':main()

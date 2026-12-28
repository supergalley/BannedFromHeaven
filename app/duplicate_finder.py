"""Staff-driven duplicate discovery and explicit, recoverable removal."""
import re
import mmap
import struct
from difflib import SequenceMatcher
from flask import Blueprint, abort, request, render_template, jsonify, redirect, url_for, flash
from flask_login import current_user
from . import db
from .models import Joke, JokeDupePair
from .routes import moderator_required

finder_bp=Blueprint('duplicate_finder',__name__,url_prefix='/moderation/find-duplicate')

def normal(text):
    return ' '.join(re.findall(r'\w+', (text or '').casefold()))

def active():
    return Joke.query.filter(Joke.review_status=='approved',Joke.is_quarantined.is_(False))

def source(id):
    joke=Joke.query.get_or_404(id)
    if joke.is_quarantined or joke.review_status not in ('approved','pending'):abort(409)
    return joke

def stored_vector(path,id):
    from .mbed_index import HEADER_STRUCT,MAGIC
    with open(path,'rb') as stream, mmap.mmap(stream.fileno(),0,access=mmap.ACCESS_READ) as data:
        magic,version,n,d=HEADER_STRUCT.unpack_from(data)
        if magic!=MAGIC or version!=1:raise ValueError('Invalid index')
        size=struct.unpack_from('<H',data,HEADER_STRUCT.size)[0]
        offset=HEADER_STRUCT.size+2+size+8
        vectors=offset+n*4
        if vectors+n*d*4>len(data):raise ValueError('Truncated index')
        for i in range(n):
            if struct.unpack_from('<I',data,offset+4*i)[0]==id:
                return list(struct.unpack_from(f'<{d}f',data,vectors+i*d*4))

@finder_bp.get('/<int:joke_id>')
@moderator_required
def index(joke_id):
    return render_template('duplicate_finder.html',suspect=source(joke_id))

@finder_bp.get('/<int:joke_id>/search')
@moderator_required
def search(joke_id):
    suspect=source(joke_id)
    query=request.args.get('q','').strip()[:500]
    mode=request.args.get('mode','text')
    candidates=active().filter(Joke.id!=joke_id)
    warning=''
    if mode=='semantic':
        from .similarity import mbed_path,meme_mbed_path,remote_embed,normalize
        from .mbed_index import top_k_file
        path=meme_mbed_path() if suspect.is_meme else mbed_path()
        hits=[]
        try:
            vector=stored_vector(path,joke_id) if path else None
            if not vector and path and not suspect.is_meme and not suspect.is_clip:
                vector=remote_embed(normalize(suspect.body)[:2000],timeout=8)
            if vector:
                hits=top_k_file(path,vector,k=40,min_score=0.55,exclude_ids={joke_id})
            else:warning='Semantic suggestions unavailable. Keyword and ID search still work.'
        except Exception:
            warning='Semantic suggestions unavailable. Keyword and ID search still work.'
        scores=dict(hits)
        rows=candidates.filter(Joke.id.in_(scores)).all() if scores else []
        rows.sort(key=lambda j:(-scores[j.id],j.created_at,j.id))
    else:
        match=re.fullmatch(r'(?:https?://[^/]+)?/jokes/(\d+)/?(?:[?#].*)?|#?(\d+)',query)
        if match:
            rows=candidates.filter(Joke.id==int(match.group(1) or match.group(2))).all()
        else:
            terms=normal(query or suspect.body)
            words=set(terms.split())
            ranked=[]
            # Read only small text fields; hydrate the ten winners separately.
            for id,body,created in candidates.with_entities(Joke.id,Joke.body,Joke.created_at).yield_per(250):
                text=normal(body);tokens=set(text.split());overlap=len(words & tokens)/max(1,len(words))
                if not overlap:continue
                score=(2 if terms and terms in text else 0)+overlap+SequenceMatcher(None,terms[:2000],text[:2000]).ratio()
                ranked.append((score,created,id))
            ranked.sort(key=lambda row:(-row[0],row[1],row[2]))
            ids=[row[2] for row in ranked[:10]]
            found={j.id:j for j in candidates.filter(Joke.id.in_(ids)).all()}
            rows=[found[id] for id in ids]
    return jsonify(html=render_template('duplicate_candidates.html',jokes=rows[:10],suspect=suspect),warning=warning)

@finder_bp.route('/<int:joke_id>/confirm/<int:original_id>',methods=['GET','POST'])
@moderator_required
def confirm(joke_id,original_id):
    suspect=source(joke_id);original=active().filter_by(id=original_id).first_or_404()
    if suspect.id==original.id:abort(400)
    if request.method=='POST':
        if request.form.get('source_date')!=suspect.created_at.isoformat() or request.form.get('original_date')!=original.created_at.isoformat():abort(409)
        from .duplicates import resolve_dupe_pair
        pair=JokeDupePair.query.filter_by(joke_older_id=original.id,joke_newer_id=suspect.id).first()
        if pair is None:
            pair=JokeDupePair(joke_older_id=original.id,joke_newer_id=suspect.id,score=0,method='manual',detail='Explicit moderator selection')
            db.session.add(pair);db.session.flush()
        elif pair.status!='pending':
            pair.status='pending';pair.detail='Explicit moderator selection after earlier review'
        flash(resolve_dupe_pair(pair,action='delete_newer',actor=current_user),'success')
        return redirect(url_for('main.joke_detail',joke_id=original.id))
    return render_template('duplicate_confirm.html',suspect=suspect,original=original)

import os, sys, tempfile, time
os.environ['DATABASE_URL']='sqlite:///'+tempfile.mktemp(suffix='.db')
os.environ['JWT_SECRET']='test-only-secret-that-is-at-least-32-characters'
os.environ['TEACHER_CODE']='test-teacher-code'
import main as m
from fastapi.testclient import TestClient
c=TestClient(m.app)

def signup(phone, role='student'):
    r=c.post('/api/auth/register',json={'phone':phone,'username':'Test user','password':'original-password','role':role,'teacher_code':'test-teacher-code'})
    assert r.status_code==200,r.text
    return {'Authorization':'Bearer '+r.json()['token']}

def test_reset_workflow():
    m.OWNER_PHONES.add('08030000001')
    teacher=signup('08030000001','teacher'); student=signup('08030000002')
    other_teacher=signup('08030000077','teacher')
    reset={'phone':'08030000002','password':'temporary-password'}
    assert c.post('/api/teacher/students/reset',headers=student,json=reset).status_code==403
    assert c.post('/api/teacher/students/reset',headers=other_teacher,json=reset).status_code==403
    assert c.get('/api/auth/me',headers=teacher).json()['is_owner']
    assert not c.get('/api/auth/me',headers=other_teacher).json()['is_owner']
    assert c.get('/api/owner/users',headers=other_teacher).status_code==403
    assert c.get('/api/owner/users',headers=student).status_code==403
    r=c.get('/api/owner/users',headers=teacher).json()
    assert r['total']>=3 and all('pw' not in x for x in r['users'])
    assert c.post('/api/teacher/students/reset',headers=teacher,json=reset).status_code==200
    assert c.get('/api/tests',headers=student).status_code==401
    r=c.post('/api/auth/login',json={'phone':reset['phone'],'password':reset['password']})
    assert r.status_code==200 and r.json()['user']['must_change_password']
    temporary={'Authorization':'Bearer '+r.json()['token']}
    assert c.get('/api/tests',headers=temporary).status_code==403
    r=c.post('/api/auth/change-password',headers=temporary,json={'current_password':reset['password'],'new_password':'new-personal-password'})
    assert r.status_code==200 and not r.json()['user']['must_change_password']
    assert c.get('/api/tests',headers=temporary).status_code==401
    assert c.get('/api/tests',headers={'Authorization':'Bearer '+r.json()['token']}).status_code==200
    with m.Session() as s:
        assert s.query(m.AuthAudit).count()==2
    c.post('/api/teacher/students/reset',headers=teacher,json=reset)
    with m.Session.begin() as s:
        u=s.query(m.User).filter_by(phone=reset['phone']).one();s.get(m.AuthState,u.id).reset_expires=time.time()-1
    assert c.post('/api/auth/login',json={'phone':reset['phone'],'password':reset['password']}).status_code==401

def test_publish_gate_and_scoring(monkeypatch):
    teacher=signup('08030000003','teacher'); student=signup('08030000004')
    monkeypatch.setattr(m,'extract_objectives',lambda pdf,notes=None:[{'q':'2 + 2?','o':['3','4'],'a':1,'review':True}])
    r=c.post('/api/teacher/tests/upload',headers=teacher,data={'title':'Math'},files={'file':('test.pdf',b'%PDF mock','application/pdf')})
    assert r.status_code==200 and not r.json()['published']
    tid=r.json()['id']
    assert c.post(f'/api/teacher/tests/{tid}/toggle',headers=teacher).status_code==409
    q=c.get(f'/api/teacher/tests/{tid}',headers=teacher).json()[0]
    assert c.put(f'/api/teacher/tests/{tid}/questions/{q["id"]}',headers=teacher,json={'a':1}).status_code==200
    assert c.post(f'/api/teacher/tests/{tid}/toggle',headers=teacher).status_code==200
    # Confirmed but still locked: listed for students as locked, cannot be started.
    assert [t['open'] for t in c.get('/api/tests',headers=student).json() if t['id']==tid]==[False]
    assert c.post(f'/api/tests/{tid}/start',headers=student).status_code==403
    other_teacher=signup('08030000005','teacher')
    assert c.post(f'/api/teacher/tests/{tid}/open',headers=student,json={'on':True}).status_code==403
    assert c.post(f'/api/teacher/tests/{tid}/open',headers=other_teacher,json={'on':True}).status_code==200  # any teacher
    r=c.post(f'/api/tests/{tid}/start',headers=student);assert r.status_code==200
    assert 'a' not in r.json()['questions'][0]
    aid=r.json()['id']
    # Results stay hidden until a teacher releases them.
    r=c.post(f'/api/attempts/{aid}/submit',headers=student,json={'answers':{'0':1}}).json()
    assert r['status']=='pending_release' and 'total' not in r and 'review' not in r
    row=c.get('/api/results',headers=student).json()[0]
    assert row['hidden'] and row['score'] is None and 'correct' not in row
    assert c.get(f'/api/attempts/{aid}/result',headers=student).status_code==403
    assert c.post(f'/api/teacher/tests/{tid}/release',headers=student,json={'on':True}).status_code==403
    assert c.post(f'/api/teacher/tests/{tid}/release',headers=other_teacher,json={'on':True}).status_code==200
    assert c.post(f'/api/attempts/{aid}/submit',headers=student,json={'answers':{'0':0}}).json()['total']==100
    assert c.get('/api/results',headers=student).json()[0]['score']==100
    assert c.get(f'/api/attempts/{aid}/result',headers=student).status_code==200
    # Locking again stops new starts.
    c.post(f'/api/teacher/tests/{tid}/open',headers=teacher,json={'on':False})
    assert c.post(f'/api/tests/{tid}/start',headers=student).status_code==403

def test_aloc_contract(monkeypatch):
    row={'id':'q1','text':'2 + 2?','options':{'A':'3','B':'4'},'correctAnswer':'B'}
    assert m.norm(row)['a']==1
    assert m.norm({**row,'correctAnswer':'E'}) is None
    def get(url,**kw):
        assert url.endswith('/api/v1/questions')
        assert kw['headers']['X-API-Key']=='test-key'
        assert kw['params']['examType']=='jamb'
        return m.httpx.Response(200,json={'data':[row]})
    monkeypatch.setattr(m,'ALOC_KEY','test-key');monkeypatch.setattr(m.httpx,'get',get)
    assert m.fetch_aloc('english',1)[0][0]['a']==1

def test_real_pdf_and_missing_key():
    import io
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    def pdf(lines):
        w=PdfWriter(); page=w.add_blank_page(width=600,height=800)
        font=DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type1'),NameObject('/BaseFont'):NameObject('/Helvetica')})
        page[NameObject('/Resources')]=DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):w._add_object(font)})})
        stream=DecodedStreamObject();stream.set_data(('BT /F1 12 Tf 40 750 Td 18 TL '+ ' '.join('('+s+') Tj T*' for s in lines)+' ET').encode())
        page[NameObject('/Contents')]=w._add_object(stream)
        buf=io.BytesIO();w.write(buf);return buf.getvalue()
    lines=['1. What is 2 + 2?','A. 3','B. 4','C. 5','D. 6']
    result=m.extract_objectives(pdf(lines+['Answer key','1. B']))
    assert result[0]['a']==1 and result[0]['o']==['3','4','5','6']
    # A missing answer no longer rejects the upload: the question is flagged for the teacher.
    result=m.extract_objectives(pdf(lines))
    assert result[0]['a'] is None and result[0]['review']


def test_provider_error_explains_rejection_without_exposing_token(monkeypatch):
    import pytest
    monkeypatch.setattr(m, 'ALOC_KEY', 'aloc_test_secret')
    monkeypatch.setattr(m.httpx, 'get', lambda *a, **k: m.httpx.Response(400, json={
        'message': 'Invalid subject. aloc_test_secret https://example.com/?key=secret'}))
    with pytest.raises(m.HTTPException) as err:
        m.fetch_aloc('english')
    assert 'HTTP 400 for english' in err.value.detail
    assert 'Invalid subject' in err.value.detail
    assert 'aloc_test_secret' not in err.value.detail
    assert 'key=secret' not in err.value.detail


def test_aloc_pagination_and_shared_bank(monkeypatch):
    calls = []
    def get(url, **kw):
        params = kw['params']; calls.append(params)
        assert 1 <= params['limit'] <= 15
        start = int(params.get('cursor', '0'))
        end = min(start + params['limit'], 60)
        rows = [{'id': str(i), 'text': f'Question {i}', 'options': {'a':'yes','b':'no'}, 'correctAnswer':'a'} for i in range(start,end)]
        return m.httpx.Response(200,json={'data':rows,'pagination':{'hasMore':end<60,'nextCursor':str(end)}})
    monkeypatch.setattr(m,'ALOC_KEY','test-key')
    monkeypatch.setattr(m.httpx,'get',get)
    with m.Session.begin() as db:
        db.query(m.QuestionBank).delete(); db.query(m.BankProgress).delete()
    assert len(m.get_q('english',60)) == 60
    assert len(calls) == 4
    assert len(m.get_q('english',60)) == 60
    assert len(calls) == 4


def test_aloc_comprehension_section():
    q=m.norm({'id':'p1','text':'What happened?', 'options':{'a':'A','b':'B'},'correctAnswer':'a','hasPassage':True,'section':'The passage.'})
    assert q['q'].startswith('The passage.')


def test_unseen_first_cursor_persistence_and_repeat_fallback(monkeypatch):
    calls=[]
    def page(slug, n, cursor=None):
        start=int(cursor or 0); end=min(start+n,150); calls.append(start)
        return ([{'id':str(i),'q':f'Variety {i}','o':['yes','no'],'a':0} for i in range(start,end)],
                {'nextCursor':str(end),'hasMore':end<150})
    monkeypatch.setattr(m,'_aloc_page',page)
    with m.Session.begin() as db:
        db.query(m.QuestionBank).delete(); db.query(m.BankProgress).delete()
    first=m.get_q('biology',60)
    seen={m.question_key(q):(1,1) for q in first}
    second=m.get_q('biology',60,seen)
    assert not set(map(m.question_key,first)) & set(map(m.question_key,second))
    assert calls == list(range(0,135,15))
    # Independent DB sessions retain the bank and paging cursor.
    with m.Session() as db:
        assert db.get(m.BankProgress,'biology').cursor=='135'
    seen.update({m.question_key(q):(1,2) for q in second})
    third=m.get_q('biology',60,seen)
    assert len({m.question_key(q) for q in third})==60
    assert sum(q['repeated'] for q in third)==30
    # Repeats come from the older sitting when usage counts match.
    assert {m.question_key(q) for q in third if q['repeated']} <= set(map(m.question_key,first))
    before=len(calls);m.get_q('biology',60,{})
    assert len(calls)==before


def test_provider_failure_uses_saved_bank_without_repeated_calls(monkeypatch):
    with m.Session.begin() as db:
        db.query(m.QuestionBank).delete();db.query(m.BankProgress).delete()
        for i in range(60):
            q={'id':str(i),'q':f'Cached {i}','o':['yes','no'],'a':0}
            db.add(m.QuestionBank(subject='physics',fingerprint=m.question_key(q),data=q))
    calls=[]
    def unavailable(*args):
        calls.append(1);raise m.HTTPException(502,'Question provider returned HTTP 429.')
    monkeypatch.setattr(m,'_aloc_page',unavailable)
    assert len(m.get_q('physics',60))==60
    assert len(m.get_q('physics',60))==60
    assert len(calls)==1


def test_history_is_per_student_and_answers_stay_private():
    teacher=signup('08030000008'); other=signup('08030000009')
    with m.Session.begin() as db:
        u=db.query(m.User).filter_by(phone='08030000008').one()
        v=db.query(m.User).filter_by(phone='08030000009').one()
        q={'s':'Physics','q':'History question','o':['x','y'],'a':0,'repeated':True}
        a=m.Attempt(user_id=u.id,kind='aloc',qdata=[q],answers={},deadline=time.time()+100,submitted=True)
        db.add(a);db.flush()
        assert m.question_history(db,u.id)['physics'][m.question_key(q)][0]==1
        assert not m.question_history(db,v.id)
        assert m.payload(a)['repeated_questions']==1
        assert 'a' not in m.payload(a)['questions'][0]


def test_objective_parser_tolerates_common_pdf_layouts():
    from objective_parser import parse_objectives
    q = ['1. What is 2 + 2?', 'A. 3', 'B. 4', 'C. 5', 'D. 6', '2. Capital of Nigeria?', 'A. Lagos', 'B. Abuja', 'C. Kano', 'D. Ibadan']
    answers = lambda text: [x['correctAnswer'] for x in parse_objectives(text)]
    assert answers('\r\n'.join(q + ['Answer Key', '1. B', '2. B'])) == ['b', 'b']        # Windows line endings
    assert answers('\n'.join(q + ['ANSWER KEY: 1-B, 2-C'])) == ['b', 'c']                 # key on the heading line
    assert answers('\n'.join(q[:5] + ['Ans: B.'] + q[5:] + ['Answer: (C)'])) == ['b', 'c']  # inline variants
    assert answers('1. Noble gas, e.g. for lamps?\nA. Neon B. Iron C. Zinc D. Lead Answer: A') == ['a']
    parsed = parse_objectives('\n'.join(q[:5]) + '\n1\f' + '\n'.join(q[5:] + ['Answers', '1 B', '2 B']))
    assert parsed[0]['options']['d'] == '6'                                                 # page number dropped
    parsed = parse_objectives('Question 1: Mass 2.5 kg?\nA)\n7.5\nB)\n5\nC)\n2.5\nD)\n6\nKey\n1. A')
    assert parsed[0]['options'] == {'a': '7.5', 'b': '5', 'c': '2.5', 'd': '6'} and parsed[0]['correctAnswer'] == 'a'
    parsed = parse_objectives('1. Which moves with cilia?\nA. Amoeba\nB. Spirogyra\nC. Paramecium\nD. Euglena\nAnswer: C. Paramecium')
    assert parsed[0]['correctAnswer'] == 'c' and parsed[0]['options']['d'] == 'Euglena'   # answer with option text
    # Key table first (one cell per line, a voided entry, notes), then pages with a running header.
    key_first = ('TEACHER’S ANSWER KEY\n1\nB\n2\nNO VALID OPTION\nQuestion 2: no option is right.\n'
                 'Practice Paper\nPage 1\f' + 'Practice Paper\nPage 2\n' + '\n'.join(q[:5]) + '\f'
                 'Practice Paper\nPage 3\n' + '\n'.join(q[5:]))
    parsed = parse_objectives(key_first)
    assert [x['correctAnswer'] for x in parsed] == ['b', ''] and parsed[1]['voided'] and parsed[1]['needs_review']
    assert parsed[0]['options']['d'] == '6' and not parsed[0]['needs_review']            # header not in option
    parsed = parse_objectives('1. Convert 101■ to base ten.\nA. 3\nB. 4\nC. 5\nD. 6\nAnswer key\n1. C')
    assert parsed[0]['correctAnswer'] == 'c' and parsed[0]['broken_symbols'] and parsed[0]['needs_review']


def test_student_can_reopen_own_result_breakdown_only(monkeypatch):
    teacher=signup('08030000021','teacher'); student=signup('08030000022'); other=signup('08030000023')
    monkeypatch.setattr(m,'extract_objectives',lambda pdf,notes=None:[{'q':'2 + 2?','o':['3','4'],'a':1,'review':False},
                                                         {'q':'3 + 3?','o':['6','7'],'a':0,'review':False},
                                                         {'q':'1 + 1?','o':['2','5'],'a':0,'review':False}])
    tid=c.post('/api/teacher/tests/upload',headers=teacher,data={'title':'Sums'},files={'file':('t.pdf',b'%PDF mock','application/pdf')}).json()['id']
    c.post(f'/api/teacher/tests/{tid}/toggle',headers=teacher)
    c.post(f'/api/teacher/tests/{tid}/open',headers=teacher,json={'on':True})
    c.post(f'/api/teacher/tests/{tid}/release',headers=teacher,json={'on':True})
    aid=c.post(f'/api/tests/{tid}/start',headers=student).json()['id']
    assert c.get(f'/api/attempts/{aid}/result',headers=student).status_code==404      # not submitted yet
    c.post(f'/api/attempts/{aid}/submit',headers=student,json={'answers':{'0':1,'1':1}})
    r=c.get(f'/api/attempts/{aid}/result',headers=student)
    assert r.status_code==200 and r.json()['title']=='Sums'
    review=r.json()['review']
    assert [(q['you'],q['a']) for q in review]==[(1,1),(1,0),(None,0)]                 # right, wrong, unanswered
    assert c.get(f'/api/attempts/{aid}/result',headers=other).status_code==404        # another student's result
    row=c.get('/api/results',headers=student).json()[0]
    assert row['id']==aid and (row['correct'],row['wrong'],row['skipped'],row['total'])==(1,1,1,3)
    assert c.get('/api/results',headers=other).json()==[]                              # each student sees only their own


def test_teacher_fixes_lost_maths_symbols_before_publishing(monkeypatch):
    teacher=signup('08030000031','teacher')
    monkeypatch.setattr(m,'extract_objectives',lambda pdf,notes=None:[
        {'q':'Convert 101■ to base ten.','o':['3','4','5','6'],'a':2,'review':True},
        {'q':'Evaluate 3/5 + 2/3','o':['17/15','16/15','13/15','11/15'],'a':None,'review':True}])
    tid=c.post('/api/teacher/tests/upload',headers=teacher,files={'file':('t.pdf',b'%PDF-1.4','application/pdf')},
               data={'title':'Maths'}).json()['id']
    q1,q2=c.get(f'/api/teacher/tests/{tid}',headers=teacher).json()
    assert q2['a'] is None and q1['review'] and q2['review']
    put=lambda row,**b:c.put(f"/api/teacher/tests/{tid}/questions/{row['id']}",headers=teacher,json=b)
    r=put(q1,a=2); assert r.status_code==422 and '■' in r.json()['detail']           # still has a lost symbol
    assert c.post(f'/api/teacher/tests/{tid}/toggle',headers=teacher).status_code==409
    assert put(q1,a=2,q='Convert 101₂ to base ten.').status_code==200
    assert put(q2,a=0,o=['19/15','16/15','13/15','11/15']).status_code==200          # teacher corrected option A
    assert put(q2,a=0,o=['only one']).status_code==422                                # option count must not change
    assert c.post(f'/api/teacher/tests/{tid}/toggle',headers=teacher).json()['published']
    assert put(q1,a=2,q='Changed after publishing').status_code==409
    q1,q2=c.get(f'/api/teacher/tests/{tid}',headers=teacher).json()
    assert q1['q']=='Convert 101₂ to base ten.' and q2['o'][0]=='19/15' and not q1['review']


def register_raw(phone, role='student'):
    return c.post('/api/auth/register',json={'phone':phone,'username':'Test user','password':'original-password','role':role,'teacher_code':'test-teacher-code'})


def test_nigerian_phone_validation():
    for bad in ['08000000001','01234567890','05031234567','0703123456','080312345678','07001234567','+44 7911 123456','abc']:
        r=register_raw(bad)
        assert r.status_code==422 and 'Nigerian' in r.json()['detail'],bad
    # International and spaced forms are stored in the local 11-digit form.
    assert register_raw('+234 813 555 0001').status_code==200
    assert register_raw('08135550001').status_code==409
    assert c.post('/api/auth/login',json={'phone':'2348135550001','password':'original-password'}).status_code==200
    for good in ['07015550002','09165550003','0905-555-0004','0811 555 0005']:
        assert register_raw(good).status_code==200,good


def test_teacher_recovery_code():
    r=register_raw('08035550100','teacher')
    assert r.status_code==200
    code=r.json()['recovery_code']
    old={'Authorization':'Bearer '+r.json()['token']}
    student_code=register_raw('08035550101').json()['recovery_code']  # students get one too
    # Wrong code fails; lower case and missing dashes are accepted.
    bad=c.post('/api/auth/recover',json={'phone':'08035550100','recovery_code':'AAAA-BBBB-CCCC','new_password':'brand-new-password'})
    assert bad.status_code==401
    r=c.post('/api/auth/recover',json={'phone':'0803 555 0100','recovery_code':code.replace('-','').lower(),'new_password':'brand-new-password'})
    assert r.status_code==200 and r.json()['recovery_code']!=code
    fresh=r.json()['recovery_code']
    assert c.get('/api/auth/me',headers=old).status_code==401  # other sessions signed out
    assert c.post('/api/auth/login',json={'phone':'08035550100','password':'original-password'}).status_code==401
    assert c.post('/api/auth/login',json={'phone':'08035550100','password':'brand-new-password'}).status_code==200
    # A used code cannot be reused.
    assert c.post('/api/auth/recover',json={'phone':'08035550100','recovery_code':code,'new_password':'another-password-1'}).status_code==401
    # A code only works for its own account.
    assert c.post('/api/auth/recover',json={'phone':'08035550101','recovery_code':code,'new_password':'another-password-1'}).status_code==401
    # Students reset their own password with their own code.
    r2=c.post('/api/auth/recover',json={'phone':'08035550101','recovery_code':student_code,'new_password':'student-new-password'})
    assert r2.status_code==200 and r2.json()['user']['role']=='student' and r2.json()['recovery_code']!=student_code
    # Regenerating needs the current password and cancels the previous code.
    h={'Authorization':'Bearer '+r.json()['token']}
    assert c.post('/api/auth/recovery-code',headers=h,json={'password':'wrong-password'}).status_code==400
    newer=c.post('/api/auth/recovery-code',headers=h,json={'password':'brand-new-password'}).json()['recovery_code']
    assert c.post('/api/auth/recover',json={'phone':'08035550100','recovery_code':fresh,'new_password':'another-password-1'}).status_code==401
    assert c.post('/api/auth/recover',json={'phone':'08035550100','recovery_code':newer,'new_password':'another-password-1'}).status_code==200


def test_existing_accounts_get_a_code_once_at_sign_in():
    signup('08035550400')
    with m.Session.begin() as s:  # simulate an account created before students had codes
        s.query(m.TeacherRecovery).filter_by(user_id=s.query(m.User).filter_by(phone='08035550400').one().id).delete()
    login=lambda: c.post('/api/auth/login',json={'phone':'08035550400','password':'original-password'}).json()
    code=login()['recovery_code']
    assert 'recovery_code' not in login()  # shown only once
    assert c.post('/api/auth/recover',json={'phone':'08035550400','recovery_code':code,'new_password':'recovered-password'}).status_code==200


def test_recovery_rate_limit():
    register_raw('08035550200','teacher')
    for _ in range(5):
        assert c.post('/api/auth/recover',json={'phone':'08035550200','recovery_code':'AAAA-BBBB-CCCC','new_password':'brand-new-password'}).status_code==401
    assert c.post('/api/auth/recover',json={'phone':'08035550200','recovery_code':'AAAA-BBBB-CCCC','new_password':'brand-new-password'}).status_code==429


def test_inline_answer_at_page_bottom_is_not_a_footer():
    from objective_parser import parse_objectives
    page=lambda n,a: f"{n}. Question {n}?\nA. one\nB. two\nC. three\nD. four\nAnswer: {a}"
    qs=parse_objectives('\f'.join([page(1,'C'),page(2,'C'),page(3,'C')]))
    assert [q['correctAnswer'] for q in qs]==['c','c','c']


def test_math_jamb_pdf_parses():
    import pathlib, pytest
    pdf=pathlib.Path(__file__).parent.parent/'mathematics_jamb_standard_50_questions_with_answer_key.pdf'
    if not pdf.exists():
        pytest.skip('sample PDF not present')
    qs=m.extract_objectives(pdf.read_bytes())
    assert len(qs)==50 and qs[2]['o']==['x = 2, y = 3','x = 3, y = 2','x = 4, y = 1','x = 5, y = 2']
    assert qs[2]['a'] is None and qs[46]['a'] is None and sum(q['review'] for q in qs)==11


def test_every_teacher_sees_all_results(monkeypatch):
    owner=signup('08035550300','teacher'); other=signup('08035550301','teacher'); student=signup('08035550302')
    monkeypatch.setattr(m,'extract_objectives',lambda pdf,notes=None:[{'q':'2 + 2?','o':['3','4'],'a':1,'review':False}])
    tid=c.post('/api/teacher/tests/upload',headers=owner,data={'title':'Shared maths'},files={'file':('t.pdf',b'%PDF mock','application/pdf')}).json()['id']
    c.post(f'/api/teacher/tests/{tid}/toggle',headers=owner,json={})
    c.post(f'/api/teacher/tests/{tid}/open',headers=other,json={'on':True})
    aid=c.post(f'/api/tests/{tid}/start',headers=student).json()['id']
    assert c.post(f'/api/attempts/{aid}/submit',headers=student,json={'answers':{'0':1}}).status_code==200
    listed=[t for t in c.get('/api/teacher/all-tests',headers=other).json() if t['id']==tid][0]
    assert listed['submitted']==1 and not listed['mine'] and listed['teacher']=='Test user'
    rows=c.get(f'/api/teacher/tests/{tid}/results',headers=other).json()
    assert rows[0]['phone']=='08035550302' and rows[0]['score']==100
    assert c.get(f'/api/teacher/tests/{tid}/results',headers=student).status_code==403
    assert c.get('/api/teacher/all-tests',headers=student).status_code==403


def test_owner_reset_script(monkeypatch, capsys):
    import reset_password, getpass
    signup('09162184701','teacher')
    answers=iter(['owner-new-password','owner-new-password'])
    monkeypatch.setattr(getpass,'getpass',lambda prompt='':next(answers))
    monkeypatch.setenv('DATABASE_URL',os.environ['DATABASE_URL'])
    monkeypatch.setattr(sys,'argv',['reset_password.py','+234 916 218 4701'])
    reset_password.main()
    code=capsys.readouterr().out.split('not shown again):')[1].split()[0]
    assert c.post('/api/auth/login',json={'phone':'09162184701','password':'owner-new-password'}).status_code==200
    r=c.post('/api/auth/recover',json={'phone':'09162184701','recovery_code':code,'new_password':'after-recovery-pw'})
    assert r.status_code==200


def test_parser_flags_problems_instead_of_rejecting():
    from objective_parser import parse_objectives
    q = lambda n, extra='': f'{n}. Question {n}?\nA. one\nB. two\nC. three\nD. four{extra}'
    # Numbered cover-page instructions are skipped; the real questions start again at 1.
    notes = []
    parsed = parse_objectives('Instructions\n1. Answer all questions.\n2. Each carries 1 mark.\n'
                              + q(1, '\nAnswer: B') + '\n' + q(2, '\nAnswer: C'), notes)
    assert [x['correctAnswer'] for x in parsed] == ['b', 'c'] and not any(x['needs_review'] for x in parsed)
    # A theory section after the objectives is not glued onto the last option.
    parsed = parse_objectives(q(1, '\nAnswer: A') + '\nSECTION B: Theory\n1. Explain inertia.\n2. Define force.')
    assert len(parsed) == 1 and parsed[0]['options']['d'] == 'four'
    # Missing answer, key/inline disagreement, answer not among options, three options: all flagged, none rejected.
    notes = []
    parsed = parse_objectives(q(1) + '\n' + q(2, '\nAnswer: A') + '\n3. Pick one\nA. x\nB. y\nC. z\nAnswer: E\n'
                              + q(4) + '\nAnswer key\n2. B\n4. D', notes)
    assert [x['correctAnswer'] for x in parsed] == ['', '', '', 'd']
    assert [x['needs_review'] for x in parsed] == [True, True, True, False]
    assert list(parsed[2]['options']) == ['a', 'b', 'c'] and 'disagree' in parsed[1]['explanation']
    assert any('1, 2, 3' in n for n in notes)
    # Conflicting key entries are flagged too.
    parsed = parse_objectives(q(1) + '\nAnswer key\n1. A\n1. B')
    assert parsed[0]['needs_review'] and parsed[0]['correctAnswer'] == ''
    # Only a file with no numbered objective questions at all is rejected.
    import pytest
    with pytest.raises(ValueError):
        parse_objectives('Just a letter to parents with no questions in it at all.')


def test_flagged_upload_must_be_fixed_before_publishing(monkeypatch):
    teacher = signup('08035550500', 'teacher')
    monkeypatch.setattr(m, 'extract_objectives',
                        lambda pdf, notes=None: [{'q': 'No key?', 'o': ['1', '2', '3', '4'], 'a': None, 'review': True}])
    r = c.post('/api/teacher/tests/upload', headers=teacher, data={'title': 'Flagged'},
               files={'file': ('t.pdf', b'%PDF mock', 'application/pdf')})
    assert r.status_code == 200 and r.json()['flagged'] == 1
    tid = r.json()['id']
    assert c.post(f'/api/teacher/tests/{tid}/toggle', headers=teacher).status_code == 409   # can't publish yet
    q = c.get(f'/api/teacher/tests/{tid}', headers=teacher).json()[0]
    assert q['a'] is None
    assert c.put(f'/api/teacher/tests/{tid}/questions/{q["id"]}', headers=teacher, json={'a': 2}).status_code == 200
    assert c.post(f'/api/teacher/tests/{tid}/toggle', headers=teacher).status_code == 200


def test_answer_with_option_text_in_brackets_and_end_marker():
    from objective_parser import parse_objectives
    parsed = parse_objectives('SECTION A | Questions 1-2\n1.\nForce on 5 kg at 4 m/s2?\nA. 10 N\nB. 15 N\nC. 20 N\nD. 25 N\n'
                              'Answer: C  (20 N)\n2.\nUnit of momentum?\nA. N\nB. J\nC. kgm/s\nD. W\nAnswer: C (kgm/s)\n'
                              '— End of Questions —')
    assert [x['correctAnswer'] for x in parsed] == ['c', 'c'] and parsed[1]['options']['d'] == 'W'

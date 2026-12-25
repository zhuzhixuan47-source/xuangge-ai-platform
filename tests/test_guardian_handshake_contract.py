import unittest
from xg_platform.guardian_handshake_contract import (
    HandshakeIdentity, HandshakeRole, HandshakeState, HandshakeMessage,
    HandshakeProof, ProofStage, GuardianGatewayHandshake, HandshakeError,
    build_handshake_transcript,
)

GS="S-1-5-80-1-2-3-4-5"; KS="S-1-5-80-5-4-3-2-1"; CONN="a"*32
class FakeCrypto:
    def __init__(self): self.issued=set(); self.calls=[]
    def create_proof(self, transcript, role, stage):
        key=(transcript,role,stage); self.issued.add(key); self.calls.append(("create",role,stage,transcript))
        return (role.value+":"+stage.value).encode()
    def verify_proof(self, transcript, role, stage, proof):
        self.calls.append(("verify",role,stage,transcript))
        return (transcript,role,stage) in self.issued and proof==(role.value+":"+stage.value).encode()
class FakeReplay:
    def __init__(self): self.seen=set(); self.calls=[]
    def consume_once(self, session_id, client_challenge, server_challenge, connection_binding_id):
        key=(session_id,client_challenge,server_challenge,connection_binding_id); self.calls.append(key)
        if key in self.seen: return False
        self.seen.add(key); return True

def identity(role, sid, pid, creation, instance):
    return HandshakeIdentity(role,sid,pid,creation,instance)
def pair(versions=((1,0),(1,1)), minimum=(1,0), connection=CONN, replay=None, crypto=None):
    c=crypto or FakeCrypto(); r=replay or FakeReplay()
    gateway=GuardianGatewayHandshake(identity(HandshakeRole.GATEWAY,KS,101,1001,"1"*32),
        identity(HandshakeRole.GUARDIAN,GS,202,2002,"2"*32),connection,versions,minimum,c)
    guardian=GuardianGatewayHandshake(identity(HandshakeRole.GUARDIAN,GS,202,2002,"2"*32),
        identity(HandshakeRole.GATEWAY,KS,101,1001,"1"*32),connection,versions,minimum,c,r)
    return gateway,guardian,c,r

def complete(gateway,guardian):
    ch=gateway.begin_gateway()
    sh=guardian.accept_gateway_hello(ch)
    gateway.accept_guardian_hello(sh)
    cp=gateway.make_client_proof()
    guardian.verify_client_proof(cp)
    sp=guardian.make_server_proof()
    gateway.verify_server_proof(sp)
    fin=gateway.make_client_finished()
    guardian.verify_client_finished(fin)
    return ch,sh,cp,sp,fin

class HandshakeContractTests(unittest.TestCase):
    def test_mutual_handshake_establishes_both_roles(self):
        g,s,c,r=pair(); complete(g,s)
        self.assertEqual(g.state,HandshakeState.ESTABLISHED)
        self.assertEqual(s.state,HandshakeState.ESTABLISHED)
        self.assertEqual(len(r.calls),1)
    def test_transcript_binds_both_identities_challenges_versions_session_and_connection(self):
        g,s,_,_=pair(); ch=g.begin_gateway(); sh=s.accept_gateway_hello(ch)
        t=build_handshake_transcript(ch,sh,sh.selected_version)
        for value in (ch.session_id,ch.connection_binding_id,ch.challenge,sh.challenge,GS,KS,"1001","2002"):
            self.assertIn(value.encode(),t)
        self.assertIn(b'"selected":[1,1]',t)
    def test_highest_common_version_is_selected(self):
        g,s,_,_=pair(versions=((1,0),(1,1),(1,2)))
        ch=g.begin_gateway(); sh=s.accept_gateway_hello(ch)
        self.assertEqual(sh.selected_version,(1,2))
    def test_downgrade_selection_is_rejected_by_gateway(self):
        g,s,_,_=pair(); ch=g.begin_gateway(); sh=s.accept_gateway_hello(ch)
        downgraded=HandshakeMessage(sh.role,sh.identity,sh.session_id,sh.connection_binding_id,
            sh.supported_versions,sh.challenge,(1,0))
        with self.assertRaises(HandshakeError): g.accept_guardian_hello(downgraded)
        self.assertEqual(g.state,HandshakeState.FAILED)
    def test_duplicate_and_malformed_supported_versions_are_rejected(self):
        local=identity(HandshakeRole.GATEWAY,KS,101,1001,"1"*32)
        peer=identity(HandshakeRole.GUARDIAN,GS,202,2002,"2"*32)
        for versions in (((1,0),(1,0)), ((1,True),), ([1,0],), None):
            with self.subTest(versions=versions), self.assertRaises(HandshakeError):
                GuardianGatewayHandshake(local,peer,CONN,versions,(1,0),FakeCrypto())
    def test_boolean_minimum_version_is_rejected(self):
        local=identity(HandshakeRole.GATEWAY,KS,101,1001,"1"*32)
        peer=identity(HandshakeRole.GUARDIAN,GS,202,2002,"2"*32)
        with self.assertRaises(HandshakeError):
            GuardianGatewayHandshake(local,peer,CONN,((1,0),),(1,True),FakeCrypto())
    def test_no_common_version_or_below_minimum_fails_closed(self):
        c=FakeCrypto(); r=FakeReplay()
        gateway=GuardianGatewayHandshake(identity(HandshakeRole.GATEWAY,KS,1,1,"1"*32),
            identity(HandshakeRole.GUARDIAN,GS,2,2,"2"*32),CONN,((1,0),),(1,0),c)
        guardian=GuardianGatewayHandshake(identity(HandshakeRole.GUARDIAN,GS,2,2,"2"*32),
            identity(HandshakeRole.GATEWAY,KS,1,1,"1"*32),CONN,((2,0),),(1,0),c,r)
        ch=gateway.begin_gateway()
        with self.assertRaises(HandshakeError): guardian.accept_gateway_hello(ch)
        self.assertEqual(guardian.state,HandshakeState.FAILED)
    def test_identity_mismatch_rejected_before_proof(self):
        g,s,_,_=pair(); ch=g.begin_gateway()
        wrong=HandshakeMessage(ch.role,identity(HandshakeRole.GATEWAY,"S-1-5-80-9-8-7-6-5",101,1001,"1"*32),
            ch.session_id,ch.connection_binding_id,ch.supported_versions,ch.challenge)
        with self.assertRaises(HandshakeError): s.accept_gateway_hello(wrong)
        self.assertEqual(s.state,HandshakeState.FAILED)
    def test_connection_binding_mismatch_rejected(self):
        g,s,_,_=pair(); ch=g.begin_gateway()
        other=HandshakeMessage(ch.role,ch.identity,ch.session_id,"b"*32,ch.supported_versions,ch.challenge)
        with self.assertRaises(HandshakeError): s.accept_gateway_hello(other)
    def test_session_mismatch_rejected(self):
        g,s,_,_=pair(); ch=g.begin_gateway()
        other=HandshakeMessage(HandshakeRole.GUARDIAN,identity(HandshakeRole.GUARDIAN,GS,202,2002,"2"*32),
            "f"*32,CONN,((1,0),(1,1)),"c"*64,(1,1))
        with self.assertRaises(HandshakeError): g.accept_guardian_hello(other)
    def test_client_proof_is_required_before_server_proof(self):
        g,s,_,_=pair(); ch=g.begin_gateway(); sh=s.accept_gateway_hello(ch)
        with self.assertRaises(HandshakeError): s.make_server_proof()
    def test_wrong_role_or_stage_proof_rejected(self):
        g,s,_,_=pair(); ch=g.begin_gateway(); sh=s.accept_gateway_hello(ch); g.accept_guardian_hello(sh)
        cp=g.make_client_proof()
        wrong=HandshakeProof(HandshakeRole.GUARDIAN,ProofStage.CLIENT_AUTH,cp.proof)
        with self.assertRaises(HandshakeError): s.verify_client_proof(wrong)
    def test_invalid_client_proof_rejected(self):
        g,s,_,_=pair(); ch=g.begin_gateway(); sh=s.accept_gateway_hello(ch); g.accept_guardian_hello(sh)
        with self.assertRaises(HandshakeError):
            s.verify_client_proof(HandshakeProof(HandshakeRole.GATEWAY,ProofStage.CLIENT_AUTH,b"tampered"))
    def test_invalid_server_proof_rejected(self):
        g,s,_,_=pair(); ch=g.begin_gateway(); sh=s.accept_gateway_hello(ch); g.accept_guardian_hello(sh)
        cp=g.make_client_proof(); s.verify_client_proof(cp); sp=s.make_server_proof()
        with self.assertRaises(HandshakeError):
            g.verify_server_proof(HandshakeProof(HandshakeRole.GUARDIAN,ProofStage.SERVER_AUTH,b"tampered"))
    def test_finished_ack_required_for_guardian_established(self):
        g,s,_,_=pair(); ch=g.begin_gateway(); sh=s.accept_gateway_hello(ch); g.accept_guardian_hello(sh)
        cp=g.make_client_proof(); s.verify_client_proof(cp); sp=s.make_server_proof(); g.verify_server_proof(sp)
        self.assertNotEqual(s.state,HandshakeState.ESTABLISHED)
        fin=g.make_client_finished(); s.verify_client_finished(fin)
        self.assertEqual(s.state,HandshakeState.ESTABLISHED)
    def test_durable_replay_registry_is_required_for_guardian(self):
        with self.assertRaises(HandshakeError):
            GuardianGatewayHandshake(identity(HandshakeRole.GUARDIAN,GS,2,2,"2"*32),
                identity(HandshakeRole.GATEWAY,KS,1,1,"1"*32),CONN,((1,0),),(1,0),FakeCrypto(),None)
    def test_replay_registry_false_rejects_replayed_session(self):
        replay=FakeReplay(); g,s,c,_=pair(replay=replay)
        ch=g.begin_gateway(); sh=s.accept_gateway_hello(ch); g.accept_guardian_hello(sh)
        cp=g.make_client_proof(); s.verify_client_proof(cp)
        # Reusing the exact same transcript in another Guardian session must fail durable consume.
        s2=GuardianGatewayHandshake(identity(HandshakeRole.GUARDIAN,GS,202,2002,"2"*32),
            identity(HandshakeRole.GATEWAY,KS,101,1001,"1"*32),CONN,((1,0),(1,1)),(1,0),c,replay)
        s2._session_id=ch.session_id; s2._peer_hello=ch; s2._local_hello=sh
        s2._transcript=build_handshake_transcript(ch,sh,sh.selected_version)
        s2.state=HandshakeState.CLIENT_HELLO_ACCEPTED
        with self.assertRaises(HandshakeError): s2.verify_client_proof(cp)
    def test_replay_registry_exception_fails_closed(self):
        class BrokenReplay:
            def consume_once(self,*args): raise OSError()
        g,s,c,_=pair(); s.replay_registry=BrokenReplay()
        ch=g.begin_gateway(); sh=s.accept_gateway_hello(ch); g.accept_guardian_hello(sh); cp=g.make_client_proof()
        with self.assertRaises(HandshakeError): s.verify_client_proof(cp)
        self.assertEqual(s.state,HandshakeState.FAILED)
    def test_repeated_messages_and_wrong_state_are_rejected(self):
        g,s,_,_=pair(); ch=g.begin_gateway()
        with self.assertRaises(HandshakeError): g.begin_gateway()
        s.accept_gateway_hello(ch)
        with self.assertRaises(HandshakeError): s.accept_gateway_hello(ch)
    def test_reconnect_uses_fresh_session_and_challenge(self):
        g1,_,_,_=pair(); g2,_,_,_=pair()
        h1=g1.begin_gateway(); h2=g2.begin_gateway()
        self.assertNotEqual(h1.session_id,h2.session_id)
        self.assertNotEqual(h1.challenge,h2.challenge)
    def test_close_invalidates_session_transcript(self):
        g,s,_,_=pair(); ch=g.begin_gateway(); sh=s.accept_gateway_hello(ch)
        g.close()
        self.assertEqual(g.state,HandshakeState.CLOSED)
        with self.assertRaises(HandshakeError): g.make_client_proof()
    def test_no_win32_or_crypto_algorithm_implementation(self):
        import xg_platform.guardian_handshake_contract as module
        self.assertFalse(hasattr(module,"CreateNamedPipeW"))
        self.assertFalse(hasattr(module,"HMAC"))
        self.assertFalse(hasattr(module,"AESGCM"))

if __name__=="__main__": unittest.main()






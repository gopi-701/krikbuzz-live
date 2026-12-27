"""Unit tests for Krikbuzz auth helpers."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import jwt
import pytest

import server


def test_hash_and_verify_password():
    pw = "testpass123"
    hashed = server.hash_password(pw)
    assert hashed != pw
    assert server.verify_password(pw, hashed)
    assert not server.verify_password("wrongpass", hashed)


def test_create_and_decode_token():
    token = server.create_token({"sub": "test@example.com", "role": "fan"})
    decoded = server.decode_token(token)
    assert decoded["sub"] == "test@example.com"
    assert decoded["role"] == "fan"
    assert "exp" in decoded


def test_decode_token_invalid():
    with pytest.raises(jwt.InvalidTokenError):
        server.decode_token("invalid.token.string")


def test_grounded_facts_and_answer():
    balls = [
        {"runs": 4, "wickets": 0, "batsman": "Striker", "bowler": "Fast 1"},
        {"runs": 1, "wickets": 1, "batsman": "Non-Striker", "bowler": "Fast 2"},
    ]
    facts = server.compute_facts(balls)
    assert facts["runs"] == 5
    assert facts["wickets"] == 1
    assert facts["overs"] == "0.2"
    assert facts["run_rate"] == 15.0
    assert "Striker" in server.grounded_answer("who is the top scorer?", facts)
    assert server.grounded_answer("what is the weather?", facts) == server.REFUSAL


def test_buckets():
    assert server.bucket_for(0) == "0-5"
    assert server.bucket_for(5) == "0-5"
    assert server.bucket_for(6) == "6-10"
    assert server.bucket_for(10) == "6-10"
    assert server.bucket_for(11) == "11+"

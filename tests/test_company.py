from receipt_bot.main import COMPANY_REPLY, OVERHEAD_TEXT


def test_company_reply_names_the_company():
    for text in ["W&M", "w & m holdings", "for Instastay.", "receipt\nInstastay"]:
        assert COMPANY_REPLY.search(text)
        assert OVERHEAD_TEXT.search(text)


def test_company_name_in_a_sentence_is_not_a_reply():
    assert not COMPANY_REPLY.search("InstaStay Management invoice for 22 Euston")
    assert not OVERHEAD_TEXT.search("InstaStay Management invoice for 22 Euston")

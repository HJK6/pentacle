import sqlite3
import pytest
import named_contact as directory


def add_book(library, records):
    p = library/"Application Support/AddressBook/AddressBook-v22.abcddb"
    p.parent.mkdir(parents=True)
    with sqlite3.connect(p) as con:
        con.executescript("""CREATE TABLE ZABCDRECORD(Z_PK,ZFIRSTNAME,ZLASTNAME);
        CREATE TABLE ZABCDPHONENUMBER(ZOWNER,ZFULLNUMBER,ZCOUNTRYCODE,ZEXTENSION);""")
        for i, (first, last, phones) in enumerate(records):
            con.execute("INSERT INTO ZABCDRECORD VALUES (?,?,?)",(i,first,last))
            con.executemany("INSERT INTO ZABCDPHONENUMBER VALUES (?,?,'US','')", [(i,n) for n in phones])


def chat(library, name, phone, style=45, sent=True, received=True, handles=1):
    p=library/"Messages/chat.db"
    p.parent.mkdir()
    with sqlite3.connect(p) as con:
        con.executescript("""CREATE TABLE chat(display_name,style,room_name,is_filtered,is_blackholed,chat_identifier);
        CREATE TABLE handle(id,country,service); CREATE TABLE chat_handle_join(chat_id,handle_id);
        CREATE TABLE message(is_from_me,handle_id); CREATE TABLE chat_message_join(chat_id,message_id);""")
        con.execute("INSERT INTO chat VALUES (?,?,'',0,0,?)",(name,style,phone))
        for i in range(handles):
            con.execute("INSERT INTO handle VALUES (?,'US','iMessage')",(phone,))
            con.execute("INSERT INTO chat_handle_join VALUES (1,?)",(i+1,))
        for direction in ([1] if sent else [])+([0] if received else []):
            mid=con.execute("INSERT INTO message VALUES (?,1)",(direction,)).lastrowid
            con.execute("INSERT INTO chat_message_join VALUES (1,?)",(mid,))


PHONE = "+1" + "202" + "555" + "0108"
OTHER = "+1" + "202" + "555" + "0131"


def test_contacts_and_direct_conversation_agree(tmp_path):
    add_book(tmp_path,[("Robin","Example",[PHONE])])
    chat(tmp_path,"Robin Example",PHONE)
    assert directory.resolve("Robin",library=tmp_path) == ("Robin Example",PHONE)
    assert directory.resolve("rOBIN eXAMPLE",library=tmp_path) == ("Robin Example",PHONE)


@pytest.mark.parametrize("records",[[("Robin","Example",[PHONE, OTHER])],
    [("Robin","Example",[PHONE]),("Robin","Second",[])],[]])
def test_unclear_contacts_never_choose(tmp_path,records):
    add_book(tmp_path,records)
    with pytest.raises(directory.Unresolved): directory.resolve("Robin",library=tmp_path)


@pytest.mark.parametrize("options",[{"style":43},{"sent":False},{"received":False},{"handles":2}])
def test_group_or_unestablished_conversation_refused(tmp_path,options):
    chat(tmp_path,"Robin Example",PHONE,**options)
    with pytest.raises(directory.Unresolved): directory.resolve("Robin Example",library=tmp_path)


def test_unique_direct_text_history_or_disagreement(tmp_path):
    chat(tmp_path,"Robin Example",PHONE)
    assert directory.resolve("Robin Example",library=tmp_path)[1] == PHONE
    add_book(tmp_path,[("Robin","Example",[OTHER])])
    with pytest.raises(directory.Unresolved): directory.resolve("Robin Example",library=tmp_path)


def test_email_only_conversation_can_make_first_name_ambiguous(tmp_path):
    add_book(tmp_path, [("Robin", "Example", [PHONE])])
    chat(tmp_path, "Robin Second", "fixture@example.invalid")
    with pytest.raises(directory.Unresolved):
        directory.resolve("Robin", library=tmp_path)

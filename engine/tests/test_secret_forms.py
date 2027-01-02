"""Likely secrets written in ordinary ways (spec section 3, "Secrets"): job-step command lines,
login procedures, assigned literals and connection strings are marked, what was marked before
stays marked, a few non-secrets are not, and SSIS expressions are masked in what the report
lists. Every secret here is made up."""
import json
import re
import signal

import pytest

from migrt import engine
from migrt.core.catalog import CatalogReader
from migrt.sources.sqlserver import extractor, folders, lowering, names
from migrt.sources.sqlserver import secrets as patterns


def marked(text, **kw):
    return [text[s.start:s.start + s.length] for s in patterns.in_text(text, **kw)]


def check(cases, **kw):
    """Marks nothing but the values: every (text, expected marks) pair at once."""
    wrong = {text: (marked(text, **kw), expected) for text, expected in cases if marked(text, **kw) != expected}
    assert wrong == {}, "text: (marked, expected)"


def covered(cases, **kw):
    """For every (text, secrets, non-secrets): each secret wholly inside the marks, no non-secret touched. A
    secret or non-secret is its last occurrence in the text."""
    wrong = {}
    for text, hidden, shown in cases:
        inside = {i for s in patterns.in_text(text, **kw) for i in range(s.start, s.start + s.length)}
        spot = {part: set(range(text.rindex(part), text.rindex(part) + len(part))) for part in [*hidden, *shown]}
        leaked = [part for part in hidden if not spot[part] <= inside]
        touched = [part for part in shown if spot[part] & inside]
        if leaked or touched:
            wrong[text] = {"leaked": leaked, "wrongly marked": touched, "marked": marked(text, **kw)}
    assert wrong == {}


# ---------------------------------------------------------------- the design rule: marked before, marked still

def test_design_rule_the_command_lines_that_must_stay_marked():
    covered([
        ("sqlcmd -U -Psecret1", ["secret1"], []),
        ("sqlcmd -P\nsecret1", ["secret1"], []),
        ("/SQL x /DECRYPT\r\nsecret1", ["secret1"], []),
        ("sqlcmd -P ''secret1''", ["secret1"], []),
        ("sqlcmd -P $(A)secret1$(B)", ["secret1"], []),
        # more of what is marked today
        ("sqlcmd -P-dash9", ["-dash9"], []),
        ("sqlcmd -P %x%Kx1", ["%x%Kx1"], []),
        ("mytool /de\nKx2", ["Kx2"], []),
        ('app.exe "Server=s;Password=Kx3"', ["Kx3"], []),
    ], command_line=True)


def test_design_rule_the_sql_that_must_stay_marked():
    covered([
        ("--password = hunter2", ["hunter2"], []),
        ("SET UID=sa PWD=hunter2", ["sa", "hunter2"], []),
        ("Server=s, Password=hunter2", ["hunter2"], []),
        ("sp_addlinkedsrvlogin $(srv), 'false', NULL, 'usr', 'hunter2'", ["usr", "hunter2"], []),
        # a column name and a password are not told apart: as today
        ("SELECT * FROM u WHERE password = x", ["x"], []),
        ("SELECT * FROM u WHERE (uid = 71)", ["71"], []),
        ("SELECT password = Pass FROM t", ["Pass"], []),
        ("EXEC dbo.p @password = abc123", ["abc123"], []),
        # near the values that are not marked, but not one of them
        ("Server=s;Password=@abc;", ["@abc"], []),
        ("Server=s;password =@abd;", ["@abd"], []),
        ("Server=s;Password=Nullify9;", ["Nullify9"], []),
        ("Server=s;Pwd=!x(9)", ["!x(9)"], []),
        ("Provider=x;Data Source=s;uid=qa_bob;pwd=Kx!30", ["qa_bob", "Kx!30"], []),
    ])


# ---------------------------------------------------------------- 1: job-step command lines

def test_1_options_marked_in_any_command():
    check([
        ("mytool.exe -Uqa_bob -PKx81!", ["qa_bob", "Kx81!"]),
        ("mytool.exe -S hq -U qa_bob -P Kx82", ["qa_bob", "Kx82"]),
        ('mytool -U"qa user" -P "Pa ss 3"', ["qa user", "Pa ss 3"]),
        ('mytool "-Uqa_loader" "-P Zx 9!q"', ["qa_loader", "Zx 9!q"]),
        ('mytool /decrypt "Kx 83"', ["Kx 83"]),
        ('mytool "/DECRYPT Kx85"', ["Kx85"]),
        ("plink -u notme -p notme2 -unotme3 -pnotme4", []),
    ], command_line=True)
    covered([
        ('bcp db.dbo.t out f.dat -U "qa user" -P \'Pa ss 9\'', ["qa user", "Pa ss 9"], []),
        ("mytool '-U qa_loader' '-PKx86'", ["qa_loader", "Kx86"], []),
        ("mytool /De 'Kx84'", ["Kx84"], []),
        ("mytool -Username qa_bob -Password Kx100", ["qa_bob", "Kx100"], []),
        ("mytool -user qa_bob -pass Kx101", ["qa_bob", "Kx101"], []),
        ('Connect-Thing -UserName "qa user" -PASSWORD \'Kx 103\'', ["qa user", "Kx 103"], []),
        ('Connect-Thing -User \'qa user\' -Pass "Kx 104"', ["qa user", "Kx 104"], []),
        ('Connect-Thing "-Username qa_bob" \'-Password Kx105\'', ["qa_bob", "Kx105"], []),
        ("$c = 1\r\n.\\load.ps1 -Username qa_bob `\r\n  -Password Kx106", ["qa_bob", "Kx106"], []),
    ], command_line=True)


def test_1_options_right_after_an_equals_sign():
    covered([
        ("set ARGS=/P Kx110\r\nsqlcmd -S hq %ARGS%", ["Kx110"], []),
        ("set ARGS=/U qa_loader /P Kx111\r\nosql %ARGS%", ["qa_loader", "Kx111"], []),
        ("set ARGS=-P Kx112", ["Kx112"], []),
        ("set ARGS=-Username qa_bob", ["qa_bob"], []),
        ("set ARGS=/DECRYPT Kx113", ["Kx113"], []),
        ("set ARGS=/Password Kx114\r\ndtexec /F a.dtsx %ARGS%", ["Kx114"], []),
    ], command_line=True)


def test_1_more_options_in_a_command_naming_sqlcmd_osql_or_bcp():
    check([
        ("SQLCMD.EXE /S hq /U qa_loader /P Kx120", ["qa_loader", "Kx120"]),
        ('"C:\\Tools\\SqlCmd.exe" -S hq /PKx121', ["Kx121"]),
        ("osql -S hq -z NewKx122", ["NewKx122"]),
        ("OSql -S hq -ZNewKx123", ["NewKx123"]),
        ("bcp db.dbo.t in f.dat -S hq --password Kx124", ["Kx124"]),
        ('sqlcmd -S hq /U "qa user" /P \'Kx 125\'', ["qa user", "Kx 125"]),
        ('sqlcmd -S hq "/P Kx126" "-z NewKx127"', ["Kx126", "NewKx127"]),
        # the program may be named on any line of the command, before or after the option
        ('sqlcmd -S hq -Q "SELECT 1"\r\nrobocopy a b /P Kx128', ["Kx128"]),
        ("rem load\n-z NewKx129 ^\n| BCP.exe db.dbo.t in f.dat", ["NewKx129"]),
        # no such program in the command
        ("robocopy a b /U notme /P notme2 -z notme3 -Z notme4 --password notme5", []),
    ], command_line=True)


def test_1_decrypt_password_and_user_in_a_dtexec_or_package_command():
    check([
        ("dtexec /F a.dtsx /De Kx130", ["Kx130"]),
        ("DTExec.exe /F a.dtsx /Decrypt:Kx131", ["Kx131"]),
        ("dtexec -f a.dtsx -dec Kx132", ["Kx132"]),
        ("dtexec /DTS x /Password Kx133 /User qa_bob", ["Kx133", "qa_bob"]),
        ("DTEXEC /SQL x /USER:qa_bob /pass:Kx134", ["qa_bob", "Kx134"]),
        ("dtexec /SQL x -u qa_bob -p Kx135", ["qa_bob", "Kx135"]),
        ('dtexec /F a.dtsx /Pa:"Kx 136"', ["Kx 136"]),
        ("set OPTS=/Password Kx137\r\ndtexec /F a.dtsx %OPTS%", ["Kx137"]),
        # a package option, as in an SSIS job step, without the name dtexec
        ('/SQL "\\Loads\\p" /SERVER hq /DECRYPT Kx138', ["Kx138"]),
        ('/FILE "C:\\pkgs\\p.dtsx" /Password Kx139 /User qa_bob', ["Kx139", "qa_bob"]),
        ('/ISSERVER "\\SSISDB\\a\\b\\p.dtsx" /SERVER hq /USER:qa_bob /Pass:Kx140', ["qa_bob", "Kx140"]),
        ("/dts \\MSDB\\p -p Kx141", ["Kx141"]),
        ("/sql p /De:Kx142", ["Kx142"]),
        # not these options, or no program and no package option
        ("dtexec /Project p.ispac /Package a.dtsx /Par x /D notme", []),
        ("mytool /F a.dtsx /Password notme /User notme2 /Dec:notme3", []),
    ], command_line=True)


def test_1_password_environment_assignments():
    check([
        ("set SQLCMDPASSWORD=Kx150&& sqlcmd -S hq -i a.sql", ["Kx150"]),
        ("SET OSQLPASSWORD=Kx!151 & osql -S hq", ["Kx!151"]),
        ("SQLCMDPASSWORD=Kx152 ./run.sh", ["Kx152"]),
        ('set "SQLCMDPASSWORD=Kx153"', ["Kx153"]),
        ('OSQLPASSWORD="Kx 154" ./run.sh', ["Kx 154"]),
    ], command_line=True)


# ---------------------------------------------------------------- 2: login procedures

def test_2_a_linked_server_logins_user_and_password_however_the_call_is_written():
    covered([
        ("EXEC sp_addlinkedsrvlogin 'hq',\n    'false',\n    NULL,\n    'qa_loader',\n    'Pw#2'",
         ["qa_loader", "Pw#2"], ["hq", "false"]),
        ("EXEC master.dbo.sp_addlinkedsrvlogin 'hq', -- the server, primary\r\n 'false', /* all; logins */ NULL, "
         "/* user */ 'qa_loader', -- then, the password\r\n 'Pw#3'", ["qa_loader", "Pw#3"], ["hq", "false"]),
        ("EXEC sp_addlinkedsrvlogin 'hq;east', 'false', NULL, 'qa_loader', 'Pw4'", ["qa_loader", "Pw4"],
         ["hq;east", "false"]),
        ('EXEC sp_addlinkedsrvlogin "hq", "false", NULL, "qa_loader", "Pw5"', ["qa_loader", "Pw5"],
         ["hq", "false"]),
        ("EXEC sys.sp_addlinkedsrvlogin N'hq', N'false', NULL, N'qa_loader', N'Pw''6'", ["qa_loader", "Pw''6"],
         ["hq", "false"]),
        # the next statement's literals are not the call's arguments
        ("EXEC sp_addlinkedsrvlogin 'hq', 'true'\nINSERT INTO t VALUES ('a1', 'b2', 'c3', 'd4', 'e5')", [],
         ["a1", "b2", "c3", "d4", "e5"]),
    ])


def test_2_the_password_arguments_of_the_other_login_procedures():
    check([
        ("EXEC sp_addlogin 'qa_app', 'Pw7'", ["Pw7"]),
        ("EXEC sys.sp_addlogin N'qa_app',\n -- the password, here\n N'Pw8', 'Sales'", ["Pw8"]),
        ("EXEC sp_addlogin /* name */ [qa;app], \"Pw9\"", ["Pw9"]),
        ("EXEC sp_password 'Old9', 'New9', 'qa_app'", ["Old9", "New9"]),
        ("EXEC sp_password NULL, N'New10', 'qa_app'", ["New10"]),
        ('EXEC sp_password "Old;10",\n "New11", "qa_app"', ["Old;10", "New11"]),
        ("EXEC sp_setapprole 'qa_role', 'Pw11'", ["Pw11"]),
        ("EXEC sp_setapprole 'qa;role', /* pw */\n N'Pw12'", ["Pw12"]),
    ])


def test_2_sp_passwords_named_old_and_new_literals():
    check([
        ("EXEC sp_password @old = 'Old13', @new = N'New13', @loginame = 'qa_app'", ["Old13", "New13"]),
        ("EXEC sys.sp_password @loginame = 'qa_app',\n    @new = 'New''14', -- then, the old one\n    @old='Old14'",
         ["New''14", "Old14"]),
        ("EXEC sp_password @old = NULL, @new = 'New15', @loginame = 'qa_app'", ["New15"]),
        # another procedure's @old and @new are not passwords
        ("EXEC dbo.uspRename @old = 'a', @new = 'b'", []),
    ])


def test_2_a_double_quoted_literal_assigned_to_a_password_variable():
    check([
        ('SET @pwd = "Pw20"', ["Pw20"]),
        ('SET @passwd="Pw 21"', ["Pw 21"]),
        ('SELECT @AppSecret = "Pw22"', ["Pw22"]),
        ('SET @OldPassword = "Pw23"', ["Pw23"]),
        ('EXEC dbo.p @rmtuser = "qa_remote", @rmtpassword = "Pw24"', ["qa_remote", "Pw24"]),
    ])


# ---------------------------------------------------------------- 3: assigned literals and connection strings

def test_3_a_literal_assigned_to_a_password_or_secret_name():
    check([
        ("ALTER LOGIN qa_app WITH PASSWORD = 'New1' OLD_PASSWORD = 'Old1';", ["New1", "Old1"]),
        ("UPDATE dbo.u SET [password] = N'Pw2' WHERE id = 1", ["Pw2"]),
        ("SET @passwd = 'Pw3'", ["Pw3"]),
        ("SET @AppSecretKey = 'Pw4'", ["Pw4"]),
        ("SELECT @dbPwdNew = N'Pw''5'", ["Pw''5"]),
        ("SET @PASSWORD_HASH = 'Pw6'", ["Pw6"]),
        ("CREATE LOGIN qa_app WITH PASSWORD /* new, strong */ = 'Pw7';", ["Pw7"]),
        ("CREATE DATABASE SCOPED CREDENTIAL c WITH IDENTITY = 'svc', SECRET -- the key\n = N'Pw8';", ["Pw8"]),
    ])


def test_3_a_declare_or_parameter_default_of_a_password_variable():
    check([
        ("DECLARE @pwd nvarchar(50) = N'Pw9';", ["Pw9"]),
        ("DECLARE @a int = 1, @api_secret varchar(max) = 'Pw10';", ["Pw10"]),
        ("CREATE PROCEDURE dbo.p @UserPassword nvarchar(128) = N'Pw11', @n int = 1 AS SELECT 1", ["Pw11"]),
        ("ALTER PROC dbo.p\n    @id int,\n    @passwd AS varchar(30) = 'Pw12'\nAS SELECT 1", ["Pw12"]),
    ])


def test_3_a_cast_or_convert_of_a_literal_assigned_to_a_password_variable():
    covered([
        ("SET @pwd = CAST('Pw13' AS varbinary(64))", ["Pw13"], []),
        ("SET @secret = CONVERT(nvarchar(40), N'Pw14')", ["Pw14"], []),
        ("SET @secret = convert(varbinary(20), 'Pw15', 0)", ["Pw15"], []),
        ("DECLARE @pwd sysname = CONVERT(sysname, 'Pw16');", ["Pw16"], []),
        ("DECLARE @password varbinary(128) = cast(N'Pw17' as varbinary(128));", ["Pw17"], []),
    ])


def test_3_a_connection_keys_quoted_value():
    check([
        ('Server=s;User ID="qa;loader";Password="Pw;18";', ["qa;loader", "Pw;18"]),
        ("Server=s;User ID='qa loader';Password='Pw;19';", ["qa loader", "Pw;19"]),
        ('Server=s;uid=" qa";pwd=",Pw20";', [" qa", ",Pw20"]),
        ("Server=s;Uid=' qa';Password=', Pw21';", [" qa", ", Pw21"]),
        ('AccountName=acct;ACCOUNTKEY="Ab22==";', ["Ab22=="]),
        ("Endpoint=sb://h/;SharedAccessKeyName=root;SharedAccessKey='Zz23/q=';EntityPath=e", ["Zz23/q="]),
    ])


def test_3_a_connection_keys_value_in_braces():
    covered([
        ("Driver={ODBC Driver 18 for SQL Server};Server=s;Uid={qa;user};Pwd={Pw;24};", ["qa;user", "Pw;24"], []),
        ("Server=s;User ID={ qa};Password={,Pw25};", [" qa", ",Pw25"], []),
        ("DefaultEndpointsProtocol=https;AccountName=acct;AccountKey={Ab26+cd/ef==};EndpointSuffix=x",
         ["Ab26+cd/ef=="], ["acct"]),
        ("Endpoint=sb://h/;sharedaccesskey={Zz27=}", ["Zz27="], []),
        ("SELECT * FROM OPENDATASOURCE('MSOLEDBSQL', 'Data Source=hq;User ID={qa_l};Password={Pw28};')",
         ["qa_l", "Pw28"], []),
    ])


def test_3_an_unquoted_account_key_or_shared_access_key():
    check([
        ("AccountName=a;AccountKey=Ab30+cd/ef==;x=y", ["Ab30+cd/ef=="]),
        ("Endpoint=sb://h/;SharedAccessKeyName=root;SharedAccessKey=Zz31/q=", ["Zz31/q="]),
        ("accountkey=Ab32==\r\nEndpointSuffix=x", ["Ab32=="]),
        ("SHAREDACCESSKEY=Zz33=\nEntityPath=e", ["Zz33="]),
        ("SET @cs = N'AccountName=a;AccountKey=Ab34==';", ["Ab34=="]),
        ("AccountName=a;AccountKey=@abf;", ["@abf"]),
    ])
    check([('app.exe "AccountName=a;AccountKey=Ab35==" --go', ["Ab35=="])], command_line=True)


# ---------------------------------------------------------------- 4: what is not marked

def test_4_an_unquoted_null_function_call_or_spaced_variable():
    check([(text, []) for text in (
        "SET password = NULL",
        "update dbo.u\nset\n    pwd = null",
        "Server=s;Password=NULL;",
        "SET pwd = HASHBYTES('SHA2_256', @p)",
        "UPDATE u SET password= PWDENCRYPT(@p)",
        # what today's mark swept up after the value goes with it
        "SET password = NULL WHERE id = 1",
        "SET pwd = HASHBYTES('SHA2_256', @p) WHERE id = 1",
        "UPDATE u SET password = @p, modified = 1 WHERE id = 2",
        "SET password = @p",
        "SELECT * FROM u WHERE u.pwd = @x",
        "SET @password = @other",
        "EXEC dbo.p @pwd = @x",
        "Server=s;Password= @abe;",
        "SET pwd =\n    @p",
    )])


def test_4_the_exemptions_apply_to_unquoted_account_and_shared_access_keys():
    check([(text, []) for text in (
        "AccountName=a;AccountKey=NULL;x=y",
        "SET SharedAccessKey = null",
        "SET AccountKey = HASHBYTES('SHA2_256', @p)",
        "AccountName=a;AccountKey= @abg;",
        "SET SharedAccessKey = @k",
    )])


def test_4_a_call_with_no_space_after_the_equals_sign_stays_marked():
    covered([
        ("Server=s;Password=ab(c;", ["ab(c"], []),
        ("UPDATE u SET password=PWDENCRYPT(@p)", ["PWDENCRYPT(@p)"], []),
        ("Server=s;pwd =xy(z9;", ["xy(z9"], []),
    ])


def test_4_setting_a_password_to_null_with_comments():
    covered([(text, [], ["NULL"]) for text in (
        "UPDATE u SET password /* cleared */ = NULL",
        "UPDATE u SET password = /* cleared */ NULL",
        "UPDATE u SET password = NULL /* cleared */",
        "UPDATE u SET /* a */ password /* b */ = /* c */ NULL /* d */",
        "UPDATE u SET password = -- cleared\n NULL",
        "UPDATE u SET password -- cleared\n = NULL -- done",
    )])


def test_4_a_concatenation_between_two_strings_is_not_a_literal():
    check([
        *((f"SET @cs = 'Server=s;{key}=' + @p + ';'", []) for key in (
            "Password", "User ID", "PWD", "SECRET", "uid", "AccountKey", "SharedAccessKey")),
        ("SET @cs = N'Server=s;password=' + QUOTENAME(@p) + N';';", []),
        ("SELECT @cs = 'Uid=' + @u\n    + ';Pwd=' + @p\n    + ';Encrypt=yes'", []),
        # what follows is still read
        ("SET @cs = 'Server=s;Password=' + @p + ';'; SET @pwd = 'Kx160'", ["Kx160"]),
        ("SET @cs = 'Server=s;Password=' + @p + ';Uid=qa_bob;'", ["qa_bob"]),
    ])


def test_4_a_command_value_that_is_a_variable_reference_or_the_next_option():
    check([
        ("sqlcmd -S hq -U -P -i load.sql", []),
        ("sqlcmd -S hq /U /P /E", []),
        ("sqlcmd -S hq -z -i a.sql --password -E", []),
        ("dtexec /Password /F a.dtsx", []),
        ("dtexec -p -f a.dtsx", []),
        ("dtexec /F a.dtsx /DE /Rep E", []),
        ("sqlcmd -U $user -P $(SqlPwd)", []),
        ('sqlcmd -U %SQLUSER% -P "%SQLPWD%"', []),
        ("sqlcmd -P$pw -U%who%", []),
        ("sqlcmd /P $(SqlPwd) -z %NEWPW% --password $pw", []),
        ("dtexec /F a.dtsx /De $pwd /User %who%", []),
        ("mytool /DECRYPT %PW%", []),
        ("set SQLCMDPASSWORD=%PW%&& sqlcmd -S hq", []),
        ("SQLCMDPASSWORD=$PW ./run.sh", []),
        ("set OSQLPASSWORD=$(PW) & osql -S hq", []),
    ], command_line=True)
    covered([
        ('Invoke-Sqlcmd -Password -Query "SELECT 1"', [], ["-Query"]),
        ("Invoke-Sqlcmd -Username $u -Password $p", [], ["$u", "$p"]),
        # attached, what looks like an option is a value
        ("sqlcmd -P-Kx161 -U/qa_bob", ["-Kx161", "/qa_bob"], []),
    ], command_line=True)


# What stands before a statement decides nothing about its quotes, if the text is read from its start.
BEFORE = ["", "/* don't */ ", "-- don't\n", "SELECT 'it''s\nfine';\n", "SELECT [it's] FROM t;\n",
          'SELECT "it\'s" FROM t;\n', "SELECT '--', '/*';\n"]


def test_4_a_real_literal_that_looks_like_a_concatenation_stays_marked():
    covered([(before + statement, [secret], []) for before in BEFORE for statement, secret in (
        ("ALTER LOGIN a WITH PASSWORD = '+hunter2+'", "+hunter2+"),
        ("ALTER LOGIN a WITH PASSWORD = '+@hunter2+'", "+@hunter2+"),
        ("CREATE CREDENTIAL c WITH IDENTITY = 'svc', SECRET = N'+Kx170+'", "+Kx170+"),
        ("SET @passwd = '+@Kx171+'", "+@Kx171+"),
        ("ALTER LOGIN a WITH OLD_PASSWORD = '+Kx172+'", "+Kx172+"),
        ("DECLARE @pwd sysname = '+Kx173+';", "+Kx173+"),
    )])


def test_4_a_concatenation_is_recognised_whatever_stands_before_it():
    check([*((before + "SET @cs = 'Server=s;Password=' + @p + ';'", []) for before in BEFORE),
           # the string that ends here opened on an earlier line
           ("SET @cs = 'Server=s;\nPassword=' + @p + ';'", []),
           ("SET @cs = 'Server=s;\nUid=' + @u\n + ';Pwd=' + @p + ';'", [])])


def test_4_a_new_mark_never_starts_at_a_closing_quote():
    check([(text, []) for key in ("uid", "pwd", "user id", "AccountKey", "SharedAccessKey") for text in (
        f"SELECT '{key}=' + CAST(id AS varchar(9)) AS k, 1 FROM t WHERE s = 'A'",
        f"SELECT REPLACE(s, '{key}=', 'id=') FROM t",
        f"SELECT CASE WHEN s LIKE '%{key}=' THEN 'a' END FROM t",
        f"SELECT '{key}='\n    + CAST(id AS varchar(9)) AS k, 1\nFROM t\nWHERE s = 'A'",
        f"SELECT REPLACE(s, '{key}=',\n    'id=') FROM t",
        f"SELECT CASE WHEN s LIKE '%{key}='\n    THEN 'a' END FROM t",
    )])


def test_4_an_account_or_shared_access_key_with_space_around_the_equals_sign_is_not_marked():
    check([(text, []) for text in (
        "SELECT * FROM t WHERE AccountKey = 5",
        "SELECT * FROM a JOIN b ON a.AccountKey = b.AccountKey",
        "SELECT * FROM t WHERE t.SharedAccessKey = other",
        "AccountName=a;AccountKey= Kx180;",
        "Endpoint=e;SharedAccessKey =Kx181;",
    )])


def test_2_a_procedure_name_followed_by_a_quote_is_not_a_call():
    check([(text, []) for text in (
        "SELECT * FROM sys.procedures WHERE name IN ('sp_password','sp_addlogin', 'sp_setapprole')",
        "SELECT OBJECT_ID('sp_password'), 'a', 'b'",
    )])
    # what is marked today after a linked-server procedure's quoted name stays marked, and nothing is added
    check([
        ("IF OBJECT_ID(N'sp_addlinkedsrvlogin') IS NOT NULL SELECT 'a', 'b', 'c', 'd', 'e'", ["d", "e"]),
        ("SELECT * FROM t WHERE n IN ('sp_addlinkedsrvlogin', 'a', 'b', 'c', 'd', 'e')", ["c", "d"]),
    ])


def test_3_an_end_of_case_before_a_literal_is_no_declaration():
    check([(text, []) for text in (
        "SELECT * FROM t WHERE CASE WHEN @a = 1 THEN @b ELSE @pwd END = 'abc'",
        "IF CASE WHEN @a = 1 THEN @b\n    ELSE @secret\n    END = N'abc' PRINT 1",
    )])


def test_4_a_value_whose_key_or_equals_sign_is_in_a_comment_is_never_exempt():
    covered([
        *((f"-- Password=Kx210\n{following}", ["Kx210"], []) for following in ("EXEC('x')", "NULL", "@x int")),
        *((f"/* Server=s;Password=Kx211 */\n{following}", ["Kx211"], []) for following in (
            "NULL", "EXEC('x')", "@x int")),
        # what would be exempt in SQL code is not, inside a comment
        ("-- Password=NULL", ["NULL"], []),
        ("/*\n Server=s;Password= @Kx212;\n*/", ["@Kx212"], []),
        ("-- pwd = HASHBYTES('a', 'b')", ["HASHBYTES("], []),
        ("-- old password\n= @Kx213", ["@Kx213"], []),
    ])


def test_4_sql_code_after_a_comment_is_still_exempt():
    check([(text, []) for text in (
        "/* don't */ SET password = NULL",
        "-- note\nSET password = NULL WHERE id = 1",
        "/* a\nnote */\nSET pwd = @p",
        "SELECT '--'; SET password = NULL",
    )])


def test_4_an_unquoted_value_starting_with_two_dashes_is_a_value():
    covered([
        ("Server=s;Password=--Kx220;", ["--Kx220"], []),
        ("Server=s;Password=--Kx221;Uid=qa_bob", ["--Kx221", "qa_bob"], []),
        ("SET @cs = 'Server=s;pwd=--Kx222';", ["--Kx222"], []),
        ("AccountName=a;AccountKey=--Kx223==;x=y", ["--Kx223=="], []),
    ])


BLOCK = "/*" + " x" * 2498 + "*/"       # 5000 characters
LINE = "--" + " x" * 2499 + "\n"        # 5000 characters, then the line's end


@pytest.mark.parametrize("comment", [BLOCK, LINE], ids=["block", "line"])
def test_2_a_long_comment_is_passed_over_between_arguments(comment):
    check([
        (f"EXEC sp_addlogin 'qa_app', {comment} 'Kx190'", ["Kx190"]),
        (f"EXEC sp_password {comment} 'Kx191', {comment} 'Kx192', 'qa_app'", ["Kx191", "Kx192"]),
        (f"EXEC sp_password @old = {comment} 'Kx193', @new = 'Kx194'", ["Kx193", "Kx194"]),
        (f"EXEC sp_setapprole 'qa_role', {comment} 'Kx195'", ["Kx195"]),
    ])
    covered([(f"EXEC sp_addlinkedsrvlogin 'hq', {comment} 'false', NULL, {comment} 'qa_loader', {comment} 'Kx196'",
              ["qa_loader", "Kx196"], [])])


@pytest.mark.parametrize("comment", [BLOCK, LINE], ids=["block", "line"])
def test_3_a_long_comment_is_passed_over_before_a_literal(comment):
    check([
        (f"CREATE LOGIN a WITH PASSWORD {comment} = 'Kx200'", ["Kx200"]),
        (f"SET @passwd {comment} = 'Kx201'", ["Kx201"]),
        (f"DECLARE @pwd nvarchar(9) = {comment} N'Kx202';", ["Kx202"]),
    ])


# ---------------------------------------------------------------- 6: long hostile text

SIZE = 200 * 1024


def repeated(unit):
    return unit * (SIZE // len(unit) + 1)


HOSTILE = {
    "comment_openers": repeated("/* "), "unclosed_comments": repeated("password /*"), "brackets": repeated("["),
    "line_comments": repeated("password --"), "pairs": repeated("Password=ab;"),
    "spaces_before_null": "SET password = " + " " * SIZE + "NULL",
    "spaces_before_a_literal": "password=" + " " * SIZE + "'x'",
    "long_variable_name": "@" + repeated("pwd"),
    "concatenations_on_one_line": repeated("'Password=' + @p + "),
    "plus_literals_on_one_line": repeated("PASSWORD = '+a+' "),
    "commented_pairs": repeated("-- pwd = a\n"),
    "quoted_option_and_spaces": "'-P" + " " * SIZE + "a",
}


@pytest.mark.parametrize("command_line", [False, True])
@pytest.mark.parametrize("shape", list(HOSTILE))
def test_6_200_kb_of_hostile_text_is_read_within_3_seconds(shape, command_line):
    def overrun(*_):
        raise TimeoutError("in_text took more than 3 seconds")

    before = signal.signal(signal.SIGALRM, overrun)      # a scan gone quadratic would run for minutes
    signal.setitimer(signal.ITIMER_REAL, 3)
    try:
        patterns.in_text(HOSTILE[shape], command_line=command_line)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


# ---------------------------------------------------------------- the wiring, from folders alone

JOB = "agent_job:Load"
PACKAGE = "ssis_package:Db/p.dtsx"

JOB_SCRIPT = """EXEC msdb.dbo.sp_add_job @job_name = N'Load';
EXEC msdb.dbo.sp_add_jobstep @job_name = N'Load', @step_name = N'one', @step_id = 1, @subsystem = N'CmdExec',
    @command = N'sqlcmd -S hq /U qa_loader /P Zebra-Cmd1 -i load.sql';
EXEC msdb.dbo.sp_add_jobstep @job_name = N'Load', @step_name = N'two', @step_id = 2, @subsystem = N'TSQL',
    @database_name = N'Db', @command = N'EXEC sp_password ''Zebra-Old2'', ''Zebra-New3'', ''qa_app'';';
"""

# Each variable and precedence constraint: its expression as SSIS holds it.
WHOLE_VARIABLES = {"Joined": '"Data Source=hq;Password=" + "Zebra-Var1"',
                   "Named": '@[User::DbPasswd] + "Zebra-Var2"',
                   "Upper": '"Zebra-Var3" + @[User::ApiSECRET]',
                   "Short": '@[User::PWD] == "Zebra-Var4" ? "a" : "b"'}
PATTERN_VARIABLES = {"Login": ('"Data Source=hq;User ID=qa_zebra5;"', '"Data Source=hq;User ID={};"', "qa_zebra5"),
                     "Blob": ('"AccountName=a;AccountKey={Zebra6==};"', '"AccountName=a;AccountKey={{}};"', "Zebra6==")}
PLAIN_VARIABLE = '@[User::InboxFolder] + "prices.csv"'
WHOLE_CONSTRAINTS = {"c_pwd": '@[User::Pwd] == "Zebra-Pc7"',
                     "c_secret": '@[User::ClientSecret] != "Zebra-Pc8"',
                     "c_password": '@[User::x] == "PassWord Zebra-Pc9"'}
PATTERN_CONSTRAINT = ('@[User::Conn] == "Server=hq;Uid=qa_zebra10;"', '@[User::Conn] == "Server=hq;Uid={};"',
                      "qa_zebra10")
PLAIN_CONSTRAINT = "@[User::RowsStaged] > 0"


def _xml(text):
    return text.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


def _package():
    variables = {**WHOLE_VARIABLES, **{n: v[0] for n, v in PATTERN_VARIABLES.items()}, "Plain": PLAIN_VARIABLE}
    constraints = {**WHOLE_CONSTRAINTS, "c_uid": PATTERN_CONSTRAINT[0], "c_plain": PLAIN_CONSTRAINT}
    return "\n".join([
        '<?xml version="1.0"?>',
        '<DTS:Executable xmlns:DTS="www.microsoft.com/SqlServer/Dts" DTS:refId="Package" DTS:ObjectName="P" '
        'DTS:ExecutableType="Microsoft.Package">',
        "<DTS:Variables>",
        *(f'<DTS:Variable DTS:Namespace="User" DTS:ObjectName="{name}" DTS:Expression="{_xml(expression)}">'
          '<DTS:VariableValue DTS:DataType="8">x</DTS:VariableValue></DTS:Variable>'
          for name, expression in variables.items()),
        "</DTS:Variables>",
        "<DTS:PrecedenceConstraints>",
        *(f'<DTS:PrecedenceConstraint DTS:ObjectName="{name}" DTS:From="{name}" DTS:To="b" DTS:EvalOp="1" '
          f'DTS:Expression="{_xml(expression)}" />' for name, expression in constraints.items()),
        "</DTS:PrecedenceConstraints>",
        "</DTS:Executable>"])


PROCEDURES = {
    "uspClear": "UPDATE dbo.u SET password = NULL;",
    "uspClearOne": "UPDATE dbo.u SET password = NULL WHERE id = 42;",
    "uspClearNoted": "UPDATE dbo.u SET /* a */ password /* b */ = /* c */ NULL /* d */;",
    "uspClearLined": "UPDATE dbo.u SET password = -- cleared\n    NULL; -- done",
}
CONNECT = ("CREATE PROCEDURE dbo.uspConnect @p nvarchar(50) AS\nBEGIN\n    DECLARE @cs nvarchar(200);\n"
           "    SET @cs = N'Server=s;Password=' + @p + N';';\n    SELECT @cs AS cs;\nEND;")


@pytest.fixture(scope="module")
def snapshot(tmp_path_factory):
    folder = tmp_path_factory.mktemp("secret_forms")
    batches = ["CREATE TABLE dbo.u (id int NOT NULL, password nvarchar(50) NULL);",
               *(f"CREATE PROCEDURE dbo.{name} AS\n{body}" for name, body in PROCEDURES.items()), CONNECT]
    (folder / "tables.sql").write_text("\nGO\n".join(batches) + "\nGO\n", encoding="utf-8")
    (folder / "job.sql").write_text(JOB_SCRIPT, encoding="utf-8")
    (folder / "p.dtsx").write_text(_package(), encoding="utf-8")
    return extractor.extract(None, [], folder_inputs=(folders.FolderInput(folder, "Db"),), time_zone="UTC",
                             settings=extractor.Settings({"Db": "Latin1_General_CI_AS"}, "2022", {"Db": 160},
                                                         "us_english"))


def recognised(snapshot, name):
    [found] = [r for r in engine.recognised_artefacts(snapshot) if r["name"] == name]
    return found


def setting(n):
    return f"[secret: setting {JOB}.secret_{n}]"


def test_1_a_command_steps_credentials_are_masked_where_the_job_is_listed(snapshot):
    job = recognised(snapshot, JOB)

    assert job["inventory"]["steps"][0]["command"] == f"sqlcmd -S hq /U {setting(1)} /P {setting(2)} -i load.sql"
    assert "Zebra-Cmd1" not in json.dumps(job) and "qa_loader" not in json.dumps(job)


def test_2_a_t_sql_steps_password_change_is_masked_where_the_job_is_listed(snapshot):
    job = recognised(snapshot, JOB)

    command = job["inventory"]["steps"][1]["command"]
    assert re.fullmatch(r"EXEC sp_password '\[secret: setting agent_job:Load\.secret_\d+\]', "
                        r"'\[secret: setting agent_job:Load\.secret_\d+\]', 'qa_app';", command), command
    assert "Zebra-Old2" not in json.dumps(job) and "Zebra-New3" not in json.dumps(job)


def lowered(snapshot, name):
    artefact = lowering.lower_source(CatalogReader(snapshot, names.resolve), f"Db.dbo.{name}")
    nodes = list(artefact.nodes())
    assert [n.attrs for n in nodes if "secret_setting" in n.attrs] == []
    assert artefact.secret_settings == []
    return [n.kind for n in nodes]


@pytest.mark.parametrize("name", list(PROCEDURES))
def test_4_setting_a_password_column_to_null_lowers_to_null(snapshot, name):
    kinds = lowered(snapshot, name)

    assert "null" in kinds, kinds


def test_4_a_concatenated_connection_string_lowers_with_no_setting(snapshot):
    lowered(snapshot, "uspConnect")


SETTING = r"\[secret: setting ssis_package:Db/p\.dtsx\.secret_\d+\]"


def assert_masked(package, shown, template="{}"):
    """`shown` is `template` with one named setting, which the package lists."""
    found = re.fullmatch(re.escape(template).replace(re.escape("{}"), f"({SETTING})"), shown)
    assert found, shown
    assert found[1][len("[secret: setting "):-1] in [s["setting"] for s in package["secrets"]]


def test_5_a_variable_expression_naming_a_password_or_secret_is_masked_whole(snapshot):
    package = recognised(snapshot, PACKAGE)

    shown = {v["name"]: v["expression"] for v in package["inventory"]["variables"]}
    for name in WHOLE_VARIABLES:
        assert_masked(package, shown[name])
    assert len({shown[name] for name in WHOLE_VARIABLES}) == len(WHOLE_VARIABLES)    # a setting each
    assert "Zebra-Var" not in json.dumps(package)


def test_5_a_constraint_expression_naming_a_password_or_secret_is_masked_whole(snapshot):
    package = recognised(snapshot, PACKAGE)

    shown = {c["from"]: c["expression"] for c in package["inventory"]["precedence_constraints"]}
    for name in WHOLE_CONSTRAINTS:
        assert_masked(package, shown[name])
    assert "Zebra-Pc" not in json.dumps(package)


def test_5_other_expressions_are_masked_by_the_text_patterns(snapshot):
    package = recognised(snapshot, PACKAGE)

    variables = {v["name"]: v["expression"] for v in package["inventory"]["variables"]}
    constraints = {c["from"]: c["expression"] for c in package["inventory"]["precedence_constraints"]}
    for shown, (_, template, secret) in [*((variables[n], v) for n, v in PATTERN_VARIABLES.items()),
                                         (constraints["c_uid"], PATTERN_CONSTRAINT)]:
        assert_masked(package, shown, template)
        assert secret not in json.dumps(package)
    assert variables["Plain"] == PLAIN_VARIABLE and constraints["c_plain"] == PLAIN_CONSTRAINT

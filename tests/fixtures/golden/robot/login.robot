*** Settings ***
Resource    shared.resource
Library     Collections

*** Test Cases ***
User Can Log In
    Open Login Page
    Log In    alice    secret
    Page Should Show    Welcome

*** Keywords ***
Log In
    [Arguments]    ${name}    ${password}
    Type Into    name    ${name}
    Type Into    password    ${password}
    Press Button    login
